"""Built-in T3 Companion skills."""

from __future__ import annotations

from t3_companion.skills.browser_skill import BrowserSkill
from t3_companion.skills.core_skill import CoreSkill
from t3_companion.skills.github_pr_skill import GitHubPRSkill
from t3_companion.skills.gmail_skill import GmailSkill
from t3_companion.skills.news_skill import NewsSkill
from t3_companion.skills.reminders import RemindersSkill
from t3_companion.skills.server_monitor import ServerMonitorSkill
from t3_companion.skills.t3_code_skill import T3CodeSkill

__all__ = [
    "BrowserSkill",
    "CoreSkill",
    "GmailSkill",
    "GitHubPRSkill",
    "NewsSkill",
    "RemindersSkill",
    "ServerMonitorSkill",
    "T3CodeSkill",
]
