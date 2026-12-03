"""SQLAlchemy model registry for the preserved legacy SQLite schema."""

from .base import Base
from .identity import UserModel
from .jobs import CrawlJobModel
from .legacy_extras import (
    CrawlScheduleModel,
    EmailCampaignModel,
    EmailTemplateModel,
    SubscriberModel,
)
from .news import NewsModel
from .publication import NewsletterModel
from .sources import SettingModel, SiteModel
from .taxonomy import CategoryModel

__all__ = [
    "Base",
    "CategoryModel",
    "CrawlJobModel",
    "CrawlScheduleModel",
    "EmailCampaignModel",
    "EmailTemplateModel",
    "NewsModel",
    "NewsletterModel",
    "SettingModel",
    "SiteModel",
    "SubscriberModel",
    "UserModel",
]
