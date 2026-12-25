import html
import re
from typing import Any, ClassVar

from tibiawikisql.api import Article
from tibiawikisql.models.quest import ItemReward, Quest, QuestCreature
from tibiawikisql.parsers.base import AttributeParser
from tibiawikisql.parsers import BaseParser
from tibiawikisql.schema import QuestTable
from tibiawikisql.utils import clean_links, parse_boolean, parse_integer

link_pattern = re.compile(r"\[\[([^|\]]+)")


def parse_links(value: str) -> list[str]:
    """Find all the links in a string and returns a list of them.

    Args:
        value: A string containing links.

    Returns:
        The links found in the string.

    """
    return list(link_pattern.findall(value))


def parse_text(value: str) -> str | None:
    """Get the plain text of an attribute, or `None` if it is empty or unknown."""
    return clean_links(value, strip_question_mark=True) or None


def parse_quest_log_name(value: str) -> str | None:
    """Get the name of the quest log entry, or `None` if the attribute only tells whether there is one."""
    name = parse_text(value)
    return None if name is None or name.lower() in ("yes", "no") else name


class QuestParser(BaseParser):
    """Parser for quests."""

    model = Quest
    table = QuestTable
    template_name = "Infobox_Quest"
    attribute_map: ClassVar = {
        "name": AttributeParser.required("name", html.unescape),
        "aliases": AttributeParser.optional("aka", parse_text),
        "location": AttributeParser.optional("location", clean_links),
        "is_rookgaard_quest": AttributeParser.optional("rookgaardquest", parse_boolean, False),
        "type": AttributeParser.optional("type"),
        "quest_log": AttributeParser.optional("log", lambda x: parse_boolean(x) or parse_quest_log_name(x) is not None),
        "quest_log_name": AttributeParser.optional("log", parse_quest_log_name),
        "legend": AttributeParser.optional("legend", clean_links),
        "history": AttributeParser.optional("history", parse_text),
        "level_required": AttributeParser.optional("lvl", parse_integer),
        "level_recommended": AttributeParser.optional("lvlrec", parse_integer),
        "level_note": AttributeParser.optional("lvlnote", parse_text),
        "rewards_description": AttributeParser.optional("reward", parse_text),
        "dangers_description": AttributeParser.optional("dangers", parse_text),
        "active_time": AttributeParser.optional("time"),
        "estimated_time": AttributeParser.optional("timealloc"),
        "is_premium": AttributeParser.required("premium", parse_boolean),
        "is_partially_premium": AttributeParser.optional("premium", lambda x: x.strip().lower() == "partial", False),
        "version": AttributeParser.optional("implemented"),
        "status": AttributeParser.status(),
    }

    @classmethod
    def parse_attributes(cls, article: Article) -> dict[str, Any]:
        row = super().parse_attributes(article)
        if not row:
            return row
        cls._parse_quest_rewards(row)
        cls._parse_quest_dangers(row)
        return row

    # region Auxiliary Functions

    @classmethod
    def _parse_quest_rewards(cls, row: dict[str, Any]) -> None:
        raw_attributes = row["_raw_attributes"]
        if not raw_attributes.get("reward"):
            return
        rewards = parse_links(raw_attributes["reward"])
        row["rewards"] = [ItemReward(
            item_title=reward.strip(),
        ) for reward in rewards]

    @classmethod
    def _parse_quest_dangers(cls, row: dict[str, Any]) -> None:
        raw_attributes = row["_raw_attributes"]
        if not raw_attributes.get("dangers"):
            return
        dangers = parse_links(raw_attributes["dangers"])
        row["dangers"] = [QuestCreature(creature_title=danger.strip()) for danger in dangers]

    # endregion
