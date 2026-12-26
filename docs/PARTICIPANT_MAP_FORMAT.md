# Participant map payload (#557)

Use the 2× transparent PNG behind the default-off `PARTICIPANT_MAP_PNG_ENABLED` setting. The sample PNG reduced the response body by 81% and takes the React Native `Image` path. Measure iOS hangs separately after rollout. This benchmark measures payload and server rendering. It cannot attribute the hangs in #438 or predict a change in request count.

## Generation and delivery

- `hub/tasks/mapping_tasks.py` fetches Natural Earth Admin 0 Countries at 1:110m. GeoPandas 1.0.1 plots the geometry, scikit-learn 1.5.0 clusters participants with haversine DBSCAN, and Matplotlib 3.10.1 renders the figure. SVG output comes from Matplotlib's SVG backend. PNG output comes from Agg.
- Global maps plot the country polygons and clip the viewport to latitude −60° through 85°. Country paths still contain geometry outside this viewport. The US-only branch plots a single country and uses contiguous US limits. The global payload includes 293 SVG paths in the sample. Path coordinate strings account for 263,431 bytes (84%), including repeated country-border vertices and decimals typically emitted at up to six places. The base map is inline vector geometry. Metadata and other XML contribute much less.
- `FastParticipantMap` stores the URL's backing file, format, participant count, and timestamp. The serializer exposes the persisted format verbatim alongside the URL. The new worker setting selects the renderer, filename suffix, and stored format together. The existing S3 backend infers `image/png` from the suffix and applies the configured `Cache-Control: max-age=2592000`. Each regeneration uses a new UUID filename.
- `python manage.py regenerate_map FAST_ID --wait` queues the same task and waits for its result. Celery beat queues generation at 01:00 in its configured timezone for ongoing fasts and those starting within 60 days. The map endpoint also queues regeneration for missing or day-old maps and can cache metadata for one hour.
- The app tags 2.7.0 (`502d931`), 2.7.2 (`05739a7`), 2.8.0 (`cde46d6`), 2.9.0 (`4d7daa4`), and 2.10.0 (`7b4d013`) all pass `mapData.format` and `mapData.map_url` to `MapContent`. Each compares the lowercased format to `svg`; the PNG route uses `Image` with a remote URI, 200-point height, and `contain` sizing. This is source verification. Device builds and remote image delivery still require a smoke test.

## Local benchmark

Used the repo's deterministic `generate_sample_map` (90 synthetic locations) and the exact Natural Earth 5.1.1 archive from the generator URL. Archive SHA-256 is `0f243aeac8ac6cf26f0417285b0bd33ac47f1b5bdb719fd3e0df37d03ea37110`. A local harness loaded the shapefile once and passed it into the original renderer. Render times are medians of seven warm runs per variant on the local Mac, including plotting and encoding plus cleanup/simplification where indicated. Archive download and read, client decode, and uploads are excluded. Timing varied with local load, so use the numbers as rough generation costs.

| Variant | Raw bytes | Gzip bytes | Local median |
| --- | ---: | ---: | ---: |
| Current SVG | 312,047 | 102,009 | 759 ms |
| SVG, rounded and cleaned | 214,445 | 57,267 | 1,021 ms |
| SVG, rounded, cleaned, and simplified | 179,832 | 46,247 | 1,722 ms |
| PNG 2× (712×367) | 59,507 | — | 163 ms |
| PNG 3× (1069×551) | 106,864 | — | 124 ms |
| Lossless WebP 2× | 30,426 | — | 741 ms |
| Lossless WebP 3× | 52,820 | — | 1,283 ms |
| PNG 2× with simplified geometry | 59,522 | — | 621 ms |
| SVG and PNG 2× from one figure | 371,554 combined | 161,517 combined¹ | 679 ms |

¹ Gzipped SVG plus the PNG as encoded. A client would fetch one representation. A dual rollout adds objects and needs a consumer selection rule.

The SVG cleanup trial rounded path decimals to two places, collapsed path whitespace, and removed Matplotlib metadata. It kept the existing paths, IDs, clip paths, and point symbols. The simplification trial additionally applied Shapely's topology-preserving 0.1° tolerance to each country's geometry before plotting. That can alter small islands and introduce seams where countries share borders. Gzip used Python's level-9 default. To serve compressed SVG, the object must contain actual gzip bytes with `Content-Encoding: gzip` and `Content-Type: image/svg+xml`. This saves transfer, while the decoded paths still go through `SvgUri`. A trial upload would need to verify actual delivery and decompression. Avoid enabling compression across unrelated S3 media for this option.

The raster trial saved the same 10×6 inch figure with the existing tight bounds at 72 and 108 DPI. It preserves colors, transparency, overlays and aspect ratio. A phone-width visual comparison of the SVG, cleaned SVG, simplified SVG and 2× PNG showed comparable framing and marker visibility, with minor antialiasing differences. The PNG can soften on 3× displays or wider layouts. The app places the SVG and native image in slightly different layout wrappers, so check spacing on-device. WebP delivered the smallest files here with higher encode cost and would need separate verification on the shipped native builds. Simplifying before PNG encoding did not save bytes in this sample.

## Rollout and rollback

1. Deploy the backend with the flag off. Confirm a staging worker can generate the existing SVG and that its endpoint returns `format: "svg"`.
2. Enable `PARTICIPANT_MAP_PNG_ENABLED=true` on staging generation workers, restart them, and run `python manage.py regenerate_map FAST_ID --wait` for representative global and US-only fasts with coordinates. Confirm a new `fast_maps/*.png` key, HTTP 200, `Content-Type: image/png`, `Cache-Control: max-age=2592000`, and matching `format: "png"` from the API. Allow up to one hour for metadata caching and verify on iOS and Android, including an older supported release.
3. Get explicit approval for production enablement and regeneration. For a single-fast canary, keep the flag off on normal workers and start a temporary PNG worker subscribed only to a dedicated queue. Confirm it is the sole consumer of that queue.

   ```sh
   PARTICIPANT_MAP_PNG_ENABLED=true celery -A bahk worker -Q participant-map-png-canary -n participant-map-png-canary@%h --loglevel=info
   ```

   In a separate shell using the same Celery broker, replace `FAST_ID` with the approved integer ID and dispatch the task directly to the canary queue.

   ```sh
   python manage.py shell -c 'from hub.tasks.mapping_tasks import generate_participant_map; task = generate_participant_map.apply_async(args=[FAST_ID], queue="participant-map-png-canary"); print(task.id, flush=True); print(task.get(timeout=300))'
   ```

   `regenerate_map FAST_ID --wait` sends work to the normal queue. Coordinate the canary with beat and any pending regeneration for the approved fast, since an SVG worker can overwrite the canary map if it later processes that fast. Check for a successful task result and verify delivery as in step 2, then stop the temporary worker. After approval for wider rollout, enable the flag on normal generation workers and use the daily beat or regenerate approved IDs individually.
4. Compare response bytes, worker time, map display and Sentry iOS hang rate against the baseline. At 533 fetches with the benchmark sizes, the bodies total about 32 MB instead of 166 MB, a saving of about 135 MB per week at that request volume. This is an uncompressed-body estimate using decimal MB.
5. With production approval, disable the flag and restart all generation workers, including stopping any dedicated PNG canary worker. Keep the PNG-aware worker code deployed while running `python manage.py regenerate_map FAST_ID --wait` for each affected fast, including past fasts outside the daily beat schedule. Before rolling back the worker code, verify every affected row has `format` set to `svg` and a `.svg` file, and confirm the API advertises the matching format and URL after its metadata cache expires (up to one hour). Keep prior objects available for clients using cached metadata.
6. If the worker code has already been rolled back, redeploy the PNG-aware worker code with the flag off before regenerating the affected fasts. The old worker can replace the file with an SVG while preserving a row's `png` format, which sends the app through the wrong renderer. Include rows already pointing to a `.svg` file with `format` still set to `png` in the recovery. Repeat the row and API verification in step 5 before rolling back the worker code again.

The existing generator can emit an empty file when there are no coordinates or when creation errors are swallowed. That behavior predates the flag and is unchanged by this experiment. Check canary content and participant count before widening rollout.
