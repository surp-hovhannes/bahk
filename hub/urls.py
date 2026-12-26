from django.urls import include, path
from rest_framework import routers


from .views.profile import (
    ProfileDetailView,
    ProfileImageConfirmView,
    ProfileImagePresignView,
    ProfileImageUploadView,
)
from .views.fast import (
    FastListView, 
    FastDetailView, 
    JoinFastView, 
    FastByDateView,
    FastByFeastDateView,
    FastOnDate, 
    FastOnDateWithoutUser, 
    FastParticipantsView,
    PaginatedFastParticipantsView,
    LeaveFastView, 
    FastStatsView,
    FastParticipantsMapView,
    FastIntentionView,
    RecommendedPrayersView,
)
from .views.fast_scheduling import ScheduleFastView, UnscheduleFastView
from .views.day import FastDaysListView, UserDaysView
from .views.devotionals import DevotionalByDateView, DevotionalsByFastView, DevotionalDetailView, DevotionalListView
from .views.user import (
    UserViewSet, 
    GroupViewSet, 
    RegisterView, 
    PasswordResetView,
    PasswordResetConfirmView,
    DeleteAccountView,
)
from .views.church import ChurchListView, ChurchDetailView
from .views.social_auth import (
    SocialAuthConfigView,
    SocialIdentityDetailView,
    SocialIdentityListView,
    SocialLinkView,
    SocialSignInView,
)
from .views.readings import GetDailyReadingsForDate, ReadingContextFeedbackView
from .views.feasts import (
    FeastAssignIconView,
    FeastContextFeedbackView,
    FeastMatchIconView,
    GetFeastForDate,
)
from .views.feast_contexts import (
    FeastContextDetailView,
    FeastContextHistoryView,
    FeastContextRegenerateView,
    FeastContextRestoreView,
    FeastContextTaskStatusView,
)
from .views.patristic_quotes import (
    PatristicQuoteListView,
    PatristicQuoteDetailView,
    PatristicQuotesByChurchView,
    PatristicQuotesByFastView,
    PatristicQuoteOfTheDayView,
)

from hub.views.admin import compare_reading_prompts


router = routers.DefaultRouter()
router.register(r"users", UserViewSet)
router.register(r"groups", GroupViewSet)

# Wire up our API using automatic URL routing.
# Additionally, we include login URLs for the browsable API.
urlpatterns = [
    path("", include(router.urls)),

    # User & Profile endpoints
    path('register/', RegisterView.as_view(), name='auth_register'),
    path('profile/', ProfileDetailView.as_view(), name='profile-detail'),
    path('profile/image-upload/', ProfileImageUploadView.as_view(), name='profile-image-upload'),
    path(
        'profile/image-upload/presign/',
        ProfileImagePresignView.as_view(),
        name='profile-image-upload-presign',
    ),
    path(
        'profile/image-upload/confirm/',
        ProfileImageConfirmView.as_view(),
        name='profile-image-upload-confirm',
    ),
    path('password/reset/', PasswordResetView.as_view(), name='password_reset'),
    path('password/reset/confirm/', PasswordResetConfirmView.as_view(), name='password_reset_confirm'),
    path('account/delete/', DeleteAccountView.as_view(), name='account-delete'),

    # Sign in with Apple / Google (docs/SOCIAL_AUTH.md)
    path('auth/social/', SocialSignInView.as_view(), name='social-auth'),
    path('auth/social/config/', SocialAuthConfigView.as_view(), name='social-auth-config'),
    path('auth/social/link/', SocialLinkView.as_view(), name='social-auth-link'),
    path('auth/social/identities/', SocialIdentityListView.as_view(), name='social-auth-identities'),
    path(
        'auth/social/identities/<int:pk>/',
        SocialIdentityDetailView.as_view(),
        name='social-auth-identity-detail',
    ),

    # Fast endpoints
    path('fasts/schedule/', ScheduleFastView.as_view(), name='fast-schedule'),
    path('fasts/<int:fast_id>/unschedule/', UnscheduleFastView.as_view(), name='fast-unschedule'),
    path('fasts/', FastListView.as_view(), name='fast-list'),
    path('fasts/<int:pk>/', FastDetailView.as_view(), name='fast-detail'),
    path('fasts/join/', JoinFastView.as_view(), name='fast-join'),
    path('fasts/leave/', LeaveFastView.as_view(), name='leave-fast'),
    path('fasts/by-date/', FastByDateView.as_view(), name='fast-by-date'),
    path('fasts/by-feast-date/', FastByFeastDateView.as_view(), name='fast-by-feast-date'),
    path('fasts/<int:fast_id>/participants/', FastParticipantsView.as_view(), name='fast-participants'),
    path('fasts/<int:fast_id>/participants/paginated/', PaginatedFastParticipantsView.as_view(), name='fast-participants-paginated'),
    path('fasts/stats/', FastStatsView.as_view(), name='fast-stats'),
    path('fasts/<int:fast_id>/participants/map/', FastParticipantsMapView.as_view(), name='fast-participants-map'),
    path('fasts/<int:fast_id>/intention/', FastIntentionView.as_view(), name='fast-intention'),
    path('intentions/recommend-prayers/', RecommendedPrayersView.as_view(), name='intention-recommend-prayers'),


    # TODO: Remove these legacy endpoints after frontend is updated
    path('user/fasts/', FastOnDate.as_view(), name="fast_on_date"),
    path("fast/", FastOnDateWithoutUser.as_view(), name="fast_on_date_without_user"),
   
    # Day endpoints
    path('fasts/<int:fast_id>/days/', FastDaysListView.as_view(), name='fast-days-list'),
    path('user/days/', UserDaysView.as_view(), name='user-days'),

    # Church endpoints
    path('churches/', ChurchListView.as_view(), name='church-list'),
    path('churches/<int:pk>/', ChurchDetailView.as_view(), name='church-detail'),

    # Devotional endpoints
    path('devotionals/', DevotionalListView.as_view(), name='devotional-list'),
    path('devotionals/<int:pk>/', DevotionalDetailView.as_view(), name='devotional-detail'),
    path('devotionals/by-fast/<int:fast_id>/', DevotionalsByFastView.as_view(), name='devotional-by-fast'),
    path('devotionals/by-date/', DevotionalByDateView.as_view(), name='devotional-on-date'),

    # Patristic Quotes endpoints
    path('patristic-quotes/', PatristicQuoteListView.as_view(), name='patristic-quote-list'),
    path('patristic-quotes/<int:pk>/', PatristicQuoteDetailView.as_view(), name='patristic-quote-detail'),
    path('patristic-quotes/by-church/<int:church_id>/', PatristicQuotesByChurchView.as_view(), name='patristic-quotes-by-church'),
    path('patristic-quotes/by-fast/<int:fast_id>/', PatristicQuotesByFastView.as_view(), name='patristic-quotes-by-fast'),
    path('patristic-quotes/quote-of-the-day/', PatristicQuoteOfTheDayView.as_view(), name='patristic-quote-of-the-day'),



    # Readings endpoints
    path("readings/", GetDailyReadingsForDate.as_view(), name="daily-readings"),
    path("readings/<int:pk>/feedback/", ReadingContextFeedbackView.as_view(), name="reading-context-feedback"),

    # Feasts endpoints
    path("feasts/", GetFeastForDate.as_view(), name="feast-for-date"),
    path(
        "feasts/<int:feast_id>/match-icon/",
        FeastMatchIconView.as_view(),
        name="feast-match-icon",
    ),
    path(
        "feasts/<int:feast_id>/assign-icon/",
        FeastAssignIconView.as_view(),
        name="feast-assign-icon",
    ),
    path("feasts/<int:pk>/feedback/", FeastContextFeedbackView.as_view(), name="feast-context-feedback"),
    path(
        "feasts/<int:pk>/context/",
        FeastContextDetailView.as_view(),
        name="feast-context-detail",
    ),
    path(
        "feasts/<int:pk>/context/history/",
        FeastContextHistoryView.as_view(),
        name="feast-context-history",
    ),
    path(
        "feasts/<int:pk>/context/regenerate/",
        FeastContextRegenerateView.as_view(),
        name="feast-context-regenerate",
    ),
    path(
        "feasts/<int:pk>/context/restore/",
        FeastContextRestoreView.as_view(),
        name="feast-context-restore",
    ),
    path(
        "feasts/<int:pk>/context/task/<uuid:task_id>/",
        FeastContextTaskStatusView.as_view(),
        name="feast-context-task-status",
    ),


    # Admin endpoints
    path(
        "reading/<int:reading_id>/compare-prompts/",
        compare_reading_prompts,
        name="hub_reading_compare_prompts",
    ),
]
