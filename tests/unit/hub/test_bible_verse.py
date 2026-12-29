"""Unit tests for the offline Bible corpus: BibleVerse retrieval + loader.

Covers the core building blocks a future serving-path cutover will depend on:
``BibleVerse.passage_queryset`` / ``compose_passage`` (range selection,
superscription exclusion, ``[verse]`` formatting) and the ``load_bible_hy``
management command (full rebuild, dry run, error handling).
"""

import json
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase

from hub.models import BibleVerse

V = BibleVerse.NOR_EJMIATSIN


class PassageRetrievalTests(TestCase):
    """``passage_queryset`` / ``compose_passage`` selection and formatting."""

    @classmethod
    def setUpTestData(cls):
        rows = []

        def add(book, chapter, verse, text, version=V):
            rows.append(BibleVerse(
                version=version, book=book, chapter=chapter, verse=verse, text=text,
            ))

        # GEN 1: a superscription (verse 0) plus verses 1-3.
        add("GEN", 1, 0, "Title of chapter one")
        add("GEN", 1, 1, "In the beginning")
        add("GEN", 1, 2, "And the earth")
        add("GEN", 1, 3, "And God said")
        # GEN 2: verses 1-3 (used for multi-chapter ranges).
        add("GEN", 2, 1, "Thus the heavens")
        add("GEN", 2, 2, "On the seventh day")
        add("GEN", 2, 3, "And God blessed")
        # GEN 3: verses 1-2 (end-chapter head).
        add("GEN", 3, 1, "Now the serpent")
        add("GEN", 3, 2, "And the woman said")
        # TOB 1: non-contiguous versification (skips verse 2).
        add("TOB", 1, 1, "The book of Tobit")
        add("TOB", 1, 3, "I, Tobit")
        # A different book and a different version, to prove isolation.
        add("EXO", 1, 1, "These are the names")
        add("GEN", 1, 1, "Different translation", version="Other Version")

        BibleVerse.objects.bulk_create(rows)

    def test_same_chapter_bounded_range(self):
        qs = BibleVerse.passage_queryset(V, "GEN", 1, 1, 1, 2)
        self.assertEqual([(r.chapter, r.verse) for r in qs], [(1, 1), (1, 2)])

    def test_superscription_excluded_even_when_range_starts_at_verse_one(self):
        # verse 0 must never appear in a reading, and asking for v1.. must not
        # pull the chapter title in front of it.
        qs = BibleVerse.passage_queryset(V, "GEN", 1, 1, 1, 3)
        self.assertNotIn(0, [r.verse for r in qs])
        self.assertEqual([r.verse for r in qs], [1, 2, 3])

    def test_multi_chapter_range_takes_tail_middle_and_head(self):
        # GEN 1:2 .. 3:1 -> tail of ch1, all of ch2, head of ch3.
        qs = BibleVerse.passage_queryset(V, "GEN", 1, 2, 3, 1)
        self.assertEqual(
            [(r.chapter, r.verse) for r in qs],
            [(1, 2), (1, 3), (2, 1), (2, 2), (2, 3), (3, 1)],
        )

    def test_non_contiguous_versification_preserved(self):
        qs = BibleVerse.passage_queryset(V, "TOB", 1, 1, 1, 3)
        self.assertEqual([r.verse for r in qs], [1, 3])

    def test_isolated_by_version_and_book(self):
        # The GEN 1:1 row from "Other Version" and the EXO row must not leak in.
        qs = BibleVerse.passage_queryset(V, "GEN", 1, 1, 1, 1)
        texts = [r.text for r in qs]
        self.assertEqual(texts, ["In the beginning"])

    def test_compose_passage_formats_inline_markers(self):
        out = BibleVerse.compose_passage(V, "GEN", 1, 1, 1, 3)
        self.assertEqual(out, "[1] In the beginning [2] And the earth [3] And God said")

    def test_compose_passage_multi_chapter(self):
        out = BibleVerse.compose_passage(V, "GEN", 2, 2, 3, 1)
        self.assertEqual(out, "[2] On the seventh day [3] And God blessed [1] Now the serpent")

    def test_compose_passage_absent_returns_empty_string(self):
        self.assertEqual(BibleVerse.compose_passage(V, "GEN", 99, 1, 99, 5), "")


class LoadBibleHyCommandTests(TestCase):
    """Full-rebuild loader: parsing, superscriptions, dry run, errors."""

    def _corpus(self, root: Path):
        (root / "books").mkdir(parents=True)
        (root / "usfm_mapping.json").write_text(
            json.dumps([{"idArt": 9001, "usfm": "GEN"}]), encoding="utf-8",
        )
        (root / "books" / "9001.json").write_text(json.dumps({
            "chapters": {"1": {"1": "In the beginning", "2": "And the earth"}},
            "superscriptions": {"1": "Chapter title"},
        }), encoding="utf-8")

    def test_full_rebuild_loads_verses_and_superscriptions(self):
        with TemporaryDirectory() as tmp:
            self._corpus(Path(tmp))
            call_command("load_bible_hy", dir=tmp, bible_version="TestVer", stdout=StringIO())

        rows = BibleVerse.objects.filter(version="TestVer")
        self.assertEqual(rows.count(), 3)  # 2 verses + 1 superscription (verse 0)
        self.assertTrue(rows.filter(book="GEN", chapter=1, verse=0, text="Chapter title").exists())
        # ...but the superscription is never served in a composed passage.
        self.assertEqual(
            BibleVerse.compose_passage("TestVer", "GEN", 1, 1, 1, 2),
            "[1] In the beginning [2] And the earth",
        )

    def test_rebuild_is_idempotent_and_replaces_prior_rows(self):
        with TemporaryDirectory() as tmp:
            self._corpus(Path(tmp))
            call_command("load_bible_hy", dir=tmp, bible_version="TestVer", stdout=StringIO())
            call_command("load_bible_hy", dir=tmp, bible_version="TestVer", stdout=StringIO())

        # Second run deletes the first run's rows rather than duplicating them.
        self.assertEqual(BibleVerse.objects.filter(version="TestVer").count(), 3)

    def test_dry_run_writes_nothing(self):
        with TemporaryDirectory() as tmp:
            self._corpus(Path(tmp))
            call_command(
                "load_bible_hy", dir=tmp, bible_version="TestVer",
                dry_run=True, stdout=StringIO(),
            )
        self.assertFalse(BibleVerse.objects.filter(version="TestVer").exists())

    def test_missing_mapping_raises(self):
        with TemporaryDirectory() as tmp:
            (Path(tmp) / "books").mkdir()
            with self.assertRaises(CommandError):
                call_command("load_bible_hy", dir=tmp, stdout=StringIO(), stderr=StringIO())

    def test_empty_corpus_raises(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "books").mkdir()
            (root / "usfm_mapping.json").write_text(
                json.dumps([{"idArt": 9001, "usfm": "GEN"}]), encoding="utf-8",
            )
            with self.assertRaises(CommandError):
                call_command("load_bible_hy", dir=tmp, stdout=StringIO(), stderr=StringIO())


class PsalmsCorpusTests(SimpleTestCase):
    """The checked-in Nor Ejmiatsin Psalms (2824.json) and its errata stay consistent.

    The edition follows the Septuagint psalter. Where a chapter joins two Hebrew psalms,
    the corpus continues the count (Ps 9:22-39 = Heb 10, Ps 113:9-26 = Heb 115), and
    Ps 151 is chapter 151. See hub/data/bible_hy/ERRATA.md.
    """

    ROOT = Path(settings.BASE_DIR) / "hub" / "data" / "bible_hy"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.book = json.loads((cls.ROOT / "books" / "2824.json").read_text(encoding="utf-8"))
        cls.errata = json.loads((cls.ROOT / "errata.json").read_text(encoding="utf-8"))

    def verse_numbers(self, chapter):
        return [int(v) for v in self.book["chapters"][str(chapter)]]

    def test_restarted_chapters_continue_the_count(self):
        self.assertEqual(self.verse_numbers(9), list(range(1, 40)))
        self.assertEqual(self.verse_numbers(113), list(range(1, 27)))
        self.assertEqual(self.verse_numbers(150), list(range(1, 7)))

    def test_psalm_151_is_its_own_chapter_with_a_title(self):
        self.assertEqual(self.verse_numbers(151), list(range(1, 8)))
        self.assertTrue(self.book["superscriptions"]["151"].startswith("Հաշուից դուրս"))
        self.assertEqual(self.book["superscriptions"]["150"], "Ալէլուիա")

    def test_no_verse_marker_runs_into_the_text(self):
        # Arabic digits appear only as verse/chapter numbers in this source, so a
        # digit inside a verse or title is a run-in marker (e.g. "… 1 Ինչո՞ւ").
        for chapter, verses in self.book["chapters"].items():
            for verse, text in verses.items():
                self.assertNotRegex(text, r"\d", f"Ps {chapter}:{verse}")
        for chapter, text in self.book["superscriptions"].items():
            self.assertNotRegex(text, r"\d", f"Ps {chapter} title")

    def test_counts_match_the_chapters(self):
        chapters = self.book["chapters"]
        self.assertEqual(self.book["num_chapters"], len(chapters))
        self.assertEqual(self.book["num_chapters"], 151)
        self.assertEqual(self.book["num_verses"], sum(len(v) for v in chapters.values()))

    def test_overrides_reproduce_the_book_and_leave_no_deferral(self):
        # The overrides are what the scraper applies to these chapters, so the book must
        # equal them. An overridden chapter skips the duplicate check, so a keep_first
        # deferral for it would be dead; errata.json must not list one.
        entries = [
            e for e in self.errata["resolutions"]["2824"]["entries"]
            if e["type"] == "chapter_override"
        ]
        overridden = {e["chapter"] for e in entries}
        self.assertEqual(overridden, {9, 113, 150, 151})
        for e in entries:
            with self.subTest(chapter=e["chapter"]):
                self.assertEqual(self.book["chapters"][str(e["chapter"])], e["verses"])
                self.assertEqual(
                    self.book["superscriptions"].get(str(e["chapter"])),
                    e.get("superscription"),
                )
                self.assertLessEqual(set(e["needs_review"]), set(e["verses"]))
        deferred = set(self.errata["deferred"]["2824"]["chapters"])
        self.assertFalse(deferred & overridden)


class ScraperChapterOverrideTests(SimpleTestCase):
    """``scrape_bible_hy.parse_book`` applies chapter_override superscriptions."""

    HTML = (
        "<center><b>BOOK</b></center>"
        "<center><b>1 Title one:</b></center>1 one 2 two 1 restarted 2 again"
    )

    def parse(self, entries, deferred=None):
        from scripts.scrape_bible_hy import parse_book

        return parse_book(self.HTML, resolution={"entries": entries}, deferred=deferred)

    def test_collision_without_resolution_is_a_hard_error(self):
        self.assertTrue(self.parse([])["errors"])

    def test_override_sets_superscription_and_can_add_an_unheaded_chapter(self):
        parsed = self.parse([
            {"type": "chapter_override", "chapter": 1, "superscription": "Override title",
             "verses": {"1": "one", "2": "two"}},
            {"type": "chapter_override", "chapter": 2, "superscription": "Title two",
             "verses": {"1": "restarted", "2": "again"}},
        ])
        self.assertEqual(parsed["errors"], [])
        self.assertEqual(parsed["chapters"], {1: {1: "one", 2: "two"}, 2: {1: "restarted", 2: "again"}})
        self.assertEqual(parsed["superscriptions"], {1: "Override title", 2: "Title two"})

    def test_override_without_superscription_drops_the_title(self):
        parsed = self.parse([
            {"type": "chapter_override", "chapter": 1, "verses": {"1": "one"}},
        ])
        self.assertNotIn(1, parsed["superscriptions"])
