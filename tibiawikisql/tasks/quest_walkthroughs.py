"""Task for storing the walkthroughs of quests."""
from __future__ import annotations

import json
from typing import Any, TYPE_CHECKING

from colorama import Fore, Style

from tibiawikisql import schema
from tibiawikisql.schema import QuestWalkthroughFileTable, QuestWalkthroughTable
from tibiawikisql.walkthrough import WalkthroughParser, iter_files, iter_links, normalize_title

if TYPE_CHECKING:
    import sqlite3

SUBPAGE = "/Spoiler"
LINKED_TABLES = (
    schema.ItemTable,
    schema.CreatureTable,
    schema.NpcTable,
    schema.SpellTable,
    schema.QuestTable,
    schema.AchievementTable,
    schema.OutfitTable,
    schema.MountTable,
    schema.ImbuementTable,
    schema.CharmTable,
    schema.BookTable,
    schema.ItemKeyTable,
    schema.HouseTable,
    schema.WorldTable,
    schema.UpdateTable,
)
"""The tables that walkthrough links can point to. The first one containing a title is used."""


def get_link_targets(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Get the link of every article in the database by its case-insensitive title."""
    targets: dict[str, dict[str, Any]] = {}
    for table in (linked_table.__tablename__ for linked_table in LINKED_TABLES):
        for article_id, title in conn.execute(f"SELECT article_id, title FROM {table}"):  # noqa: S608
            targets.setdefault(title.casefold(), {"title": title, "type": table, "id": article_id})
    return targets


def resolve_links(
    walkthroughs: list[list[dict[str, Any]]],
    targets: dict[str, dict[str, Any]],
    wiki_client: Any,
) -> None:
    """Add the type and ID of the linked articles that are in the database, following redirects."""
    pending: dict[str, list[dict[str, Any]]] = {}
    for blocks in walkthroughs:
        for link in iter_links(blocks):
            target = targets.get(link["title"].casefold())
            if target:
                link.update(target)
            elif link["title"]:
                pending.setdefault(link["title"], []).append(link)
    redirects = wiki_client.get_redirects(sorted(pending)) if pending else {}
    for title, redirected in redirects.items():
        target = targets.get(normalize_title(redirected).casefold())
        for link in pending.get(title, ()):
            if target:
                link.update(target)


def save_files(conn: sqlite3.Connection, names: set[str], wiki_client: Any) -> int:
    """Save the location of the files used in walkthroughs, returning how many do not exist."""
    found = 0
    for file in wiki_client.get_images_info(sorted(names), include_video_id=True):
        if file is None:
            continue
        found += 1
        QuestWalkthroughFileTable.insert(
            conn,
            name=file.file_name,
            url=file.url,
            file_url=file.file_url,
            video_url=f"https://www.youtube.com/watch?v={file.video_id}" if file.video_id else None,
        )
    return len(names) - found


def generate_quest_walkthroughs(
    conn: sqlite3.Connection,
    *,
    wiki_client: Any,
    progress_bar: Any,
    article_label: Any,
    timed: Any,
    echo: Any,
) -> None:
    """Fetch the walkthrough of every quest and save it as structured blocks."""
    quests = {title.casefold(): article_id for article_id, title in conn.execute("SELECT article_id, title FROM quest")}
    titles = [f"{row[0]}{SUBPAGE}" for row in conn.execute("SELECT title FROM quest")]
    parser = WalkthroughParser()
    walkthroughs = []
    unparsed = []
    with (
        timed() as t,
        conn,
        progress_bar(
            wiki_client.get_articles(titles), len(titles), "Fetching quest walkthroughs", item_show_func=article_label,
        ) as bar,
    ):
        for article in bar:
            if article is None:
                continue
            try:
                blocks = parser.parse(article.content)
            except Exception as e:  # noqa: BLE001
                unparsed.append(f"{article.title} ({e!r})")
                continue
            walkthroughs.append((article, blocks))
        resolve_links([blocks for _, blocks in walkthroughs], get_link_targets(conn), wiki_client)
        files = {file for _, blocks in walkthroughs for file in iter_files(blocks) if file}
        missing_files = save_files(conn, files, wiki_client) if files else 0
        for article, blocks in walkthroughs:
            QuestWalkthroughTable.insert(
                conn,
                quest_id=quests[article.title.removesuffix(SUBPAGE).casefold()],
                title=article.title,
                content=json.dumps(blocks, ensure_ascii=False, separators=(",", ":")),
                wikitext=article.content,
                timestamp=article.timestamp,
            )
    if unparsed:
        echo(f"{Fore.RED}Could not parse {len(unparsed):,} walkthroughs: {', '.join(unparsed)}{Style.RESET_ALL}")
    if parser.unsupported:
        names = ", ".join(f"{name} ({count})" for name, count in parser.unsupported.most_common())
        echo(f"{Fore.YELLOW}\tTemplates without explicit support, saved as plain text: {names}{Style.RESET_ALL}")
    if missing_files:
        echo(f"{Fore.YELLOW}\t{missing_files:,} files used in walkthroughs do not exist.{Style.RESET_ALL}")
    echo(f"{Fore.GREEN}\tSaved {len(walkthroughs):,} walkthroughs in {t.elapsed:.2f} seconds.{Style.RESET_ALL}")
