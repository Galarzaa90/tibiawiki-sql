import datetime
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

from tests import load_resource
from tibiawikisql import generation, schema
from tibiawikisql.api import Article, Image
from tibiawikisql.models.quest import Quest
from tibiawikisql.parsers.quest import QuestParser
from tibiawikisql.tasks import images as image_tasks
from tibiawikisql.tasks.quest_walkthroughs import generate_quest_walkthroughs
from tibiawikisql.walkthrough import WalkthroughParser, iter_files

TIMESTAMP = datetime.datetime.fromisoformat("2024-01-01T00:00:00+00:00")


def parse(content: str) -> list[dict]:
    return WalkthroughParser().parse(content)


class TestWalkthroughParser(unittest.TestCase):
    def test_text(self):
        self.assertEqual(
            [
                {"type": "heading", "level": 2, "spans": [{"text": "Method"}]},
                {"type": "paragraph", "spans": [
                    {"text": "Kill "},
                    {"text": "Hunters", "link": {"title": "Hunter"}},
                    {"text": " and "},
                    {"text": "run", "bold": True},
                    {"text": "."},
                ]},
                {"type": "paragraph", "spans": [{"text": "Second paragraph."}]},
            ],
            parse("== Method ==\nKill [[Hunter]]s\nand '''run'''.\n\nSecond paragraph.\n[[Category:Quests]]"),
        )

    def test_lists(self):
        blocks = parse("* One\n** Nested\n# First\nAfter")
        self.assertEqual(
            [("list_item", 1, False), ("list_item", 2, False), ("list_item", 1, True)],
            [(b["type"], b["depth"], b["ordered"]) for b in blocks[:3]],
        )
        self.assertEqual({"type": "paragraph", "spans": [{"text": "After"}]}, blocks[3])

    def test_map_positions(self):
        position = {"x": 32964, "y": 32110, "z": 6, "zoom": 4}
        self.assertEqual(
            [{"type": "paragraph", "spans": [{"text": "Go "}, {"text": "here", "map": position}]}],
            parse("Go {{Mapper Coords|128.196|125.110|6|4|text=here}}"),
        )
        self.assertEqual(
            [{"type": "map", **position, "markers": [{"x": 33013, "y": 32095, "z": 6, "icon": ""}]}],
            parse("{{Minimap|x=128.196|y=125.110|z=6|zoom=4|width=1|mark1=128.245,125.95,6,}}"),
        )
        url = "https://tibia.fandom.com/wiki/Mapper?coords=128.196-125.110-6-4-1-1"
        self.assertEqual([{"text": "here", "map": position}], parse(f"[{url} here]")[0]["spans"])

    def test_transcript(self):
        blocks = parse("{{Infobox Transcript|\n''Player'': '''hi'''<br/ >\n[[Willie]]: Hiho ''player''.<br />\n}}")
        self.assertEqual("transcript", blocks[0]["type"])
        self.assertEqual(
            ["Player: hi", "Willie: Hiho player."],
            ["".join(span["text"] for span in line) for line in blocks[0]["lines"]],
        )

    def test_images_and_videos(self):
        self.assertEqual(
            [
                {"type": "image", "file": "Map 1.png", "caption": [{"text": "The "}, {
                    "text": "Rat", "link": {"title": "Rat"},
                }]},
                {"type": "image", "file": "Map 2.jpg", "caption": []},
                {"type": "video", "file": "Boss fight", "caption": []},
            ],
            parse("[[File:map_1.png|thumb|300px|The [[Rat]]]]\n<gallery>\nFile:Map 2.jpg\nBoss fight\n</gallery>"),
        )

    def test_invisible_characters_in_file_names(self):
        self.assertEqual("Map.png", parse("[[File:Map.png\u200e|thumb]]")[0]["file"])

    def test_table(self):
        table, = parse('{| class="wikitable"\n|+Cities\n|-\n! Item !! City\n|-\n| [[Rope]] || Thais\n|}')
        self.assertEqual([{"text": "Cities"}], table["caption"])
        self.assertEqual([[True, True], [False, False]], [[cell["header"] for cell in row] for row in table["rows"]])
        self.assertEqual({"title": "Rope"}, table["rows"][1][0]["blocks"][0]["spans"][0]["link"])

    def test_block_templates(self):
        blocks = parse(
            "{{FightTips|{{FightTip|type=use|element=Ice}}|{{FightTip|type=equip|element=Fire}}}}"
            "{{Item Obtained|Gold Coin|5|Rope|}}"
            "{{Server Message|You made it.}}"
            "{{Warning|Do '''not''' go.}}",
        )
        self.assertEqual(["fight_tip", "fight_tip", "articles", "message", "callout"], [b["type"] for b in blocks])
        self.assertEqual(
            [{"link": {"title": "Gold Coin"}, "amount": "5"}, {"link": {"title": "Rope"}}],
            blocks[2]["items"],
        )

    def test_keyword_with_link(self):
        self.assertEqual(
            [{"text": "Rope", "link": {"title": "Rope"}, "bold": True}],
            parse("{{KW|[[Rope]]}}")[0]["spans"],
        )

    def test_unsupported_template_keeps_its_text(self):
        parser = WalkthroughParser()
        blocks = parser.parse("{{New Template|some [[Rope]]|name=other}}")
        self.assertEqual("some Rope other", "".join(span["text"] for span in blocks[0]["spans"]))
        self.assertEqual({"new template": 1}, dict(parser.unsupported))

    def test_malformed_markup_does_not_affect_what_follows(self):
        blocks = parse(
            "{{Infobox Transcript|\nPlayer: Yes'''<br />\nBozo: Good.}}\n"
            "<center>\n{|\n| A<center>b\n|}\n</center>\nEnd",
        )
        self.assertEqual(["transcript", "table", "paragraph"], [b["type"] for b in blocks])


class TestQuestInfobox(unittest.TestCase):
    @staticmethod
    def parse_quest(content: str) -> Quest:
        return QuestParser.from_article(Article(article_id=1, title="Quest", timestamp=TIMESTAMP, content=content))

    def test_annihilator(self):
        quest = self.parse_quest(load_resource("content_quest.txt"))
        self.assertEqual("Anni Quest", quest.aliases)
        self.assertTrue(quest.quest_log)
        self.assertEqual("The Ultimate Challenges", quest.quest_log_name)
        self.assertTrue(quest.rewards_description.startswith("Demon Outfits and one out of four available items"))
        self.assertIn("The quest involves only Angry Demons", quest.dangers_description)

    def test_quest_log_and_premium_values(self):
        for log, expected in (("yes", (True, None)), ("no", (False, None)), ("?", (False, None))):
            with self.subTest(log=log):
                quest = self.parse_quest(f"{{{{Infobox Quest|name=A|premium=partial|log={log}}}}}")
                self.assertEqual(expected, (quest.quest_log, quest.quest_log_name))
                self.assertFalse(quest.is_premium)
                self.assertTrue(quest.is_partially_premium)


class TestWalkthroughTasks(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        schema.create_tables(self.conn)

    def test_generate_quest_walkthroughs(self):
        content = "{{Infobox Quest|name=A|premium=no}}"
        article = Article(article_id=1, title="Rat Quest", timestamp=TIMESTAMP, content=content)
        QuestParser.from_article(article).insert(self.conn)
        schema.ItemTable.insert(self.conn, article_id=2, title="Rope", timestamp=TIMESTAMP)
        client = Mock()
        client.get_articles.return_value = [
            None,
            Article(
                article_id=3, title="Rat Quest/Spoiler", timestamp=TIMESTAMP,
                content="[[rope]] [[Ropes]] [[Nothing]] [[File:A.png]] [[File:Fight]]",
            ),
        ]
        client.get_redirects.return_value = {"Ropes": "Rope"}
        client.get_images_info.return_value = [
            Image(article_id=4, title="File:A.png", timestamp=TIMESTAMP, file_url="https://a"),
            Image(article_id=5, title="File:Fight", timestamp=TIMESTAMP, file_url="https://b", video_id="xyz"),
        ]
        generate_quest_walkthroughs(
            self.conn,
            wiki_client=client,
            progress_bar=generation.progress_bar,
            article_label=generation.article_label,
            timed=generation.timed,
            echo=Mock(),
        )

        client.get_articles.assert_called_once_with(["Rat Quest/Spoiler"])
        walkthrough = Quest.get_by_title(self.conn, "Rat Quest").walkthrough
        links = [span["link"] for span in walkthrough.blocks[0]["spans"] if "link" in span]
        rope = {"title": "Rope", "type": "item", "id": 2}
        self.assertEqual([rope, rope, {"title": "Nothing"}], links)
        self.assertEqual(["A.png", "Fight"], sorted(iter_files(walkthrough.blocks)))
        self.assertEqual(
            [("A.png", None), ("Fight", "https://www.youtube.com/watch?v=xyz")],
            [tuple(r) for r in self.conn.execute("SELECT name, video_url FROM quest_walkthrough_file ORDER BY name")],
        )

    def save_images(self, session: Mock) -> Mock:
        echo = Mock()
        with patch("tibiawikisql.tasks.images.requests.Session", return_value=session):
            image_tasks.save_walkthrough_images(
                self.conn, progress_bar=generation.progress_bar, timed=generation.timed, echo=echo,
            )
        return echo

    def in_temporary_directory(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder.name)

    def test_images_are_downloaded_once_per_version(self):
        self.in_temporary_directory()
        schema.QuestWalkthroughFileTable.insert(self.conn, name="A.png", url="u", file_url="https://a?cb=1")
        schema.QuestWalkthroughFileTable.insert(self.conn, name="V", url="u", file_url="https://v", video_url="y")
        session = Mock()
        session.get.return_value.content = b"image"
        self.save_images(session)
        self.save_images(session)
        session.get.assert_called_once_with("https://a?cb=1")
        self.assertEqual(
            [("A.png", b"image"), ("V", None)],
            [tuple(r) for r in self.conn.execute("SELECT name, image FROM quest_walkthrough_file ORDER BY name")],
        )

        self.conn.execute("UPDATE quest_walkthrough_file SET file_url = 'https://a?cb=2' WHERE name = 'A.png'")
        self.save_images(session)
        self.assertEqual(2, session.get.call_count)

    def test_images_stop_when_server_is_unavailable(self):
        self.in_temporary_directory()
        for i in range(30):
            schema.QuestWalkthroughFileTable.insert(self.conn, name=f"{i}.png", url="u", file_url="https://a")
        session = Mock()
        session.get.return_value.raise_for_status.side_effect = requests.HTTPError("403")
        echo = self.save_images(session)
        self.assertEqual(image_tasks.MAX_CONSECUTIVE_FAILURES, session.get.call_count)
        self.assertIn("Could not fetch 30", " ".join(call.args[0] for call in echo.call_args_list))
        with open("images/quest_walkthrough_file/cache_info.json") as f:
            self.assertEqual({}, json.load(f))
