"""Search. Wikipedia is free and needs no key, but it is not a search of the whole web."""

import threading
import time
from collections.abc import Callable
from typing import Any

import httpx
from pydantic import BaseModel, Field

WIKIPEDIA_API = "https://en.wikipedia.org/w/api.php"
SECONDS_BETWEEN_REQUESTS = 1.0


class SearchInput(BaseModel):
    query: str = Field(min_length=2, max_length=200, description="Short search words")


def make_wikipedia_search(contact: str) -> Callable[[SearchInput, Any], dict[str, Any]]:
    """Wikimedia's robot policy asks scripts to name a contact and send one request at a time.

    https://wikitech.wikimedia.org/wiki/Robot_policy
    """
    headers = {
        "User-Agent": f"AgentOrchestrationLearningBot/0.1 ({contact}) httpx/{httpx.__version__}"
    }
    lock = threading.Lock()

    def search(data: SearchInput, _context: Any) -> dict[str, Any]:
        with lock:
            response = httpx.get(
                WIKIPEDIA_API,
                headers=headers,
                timeout=15,
                params={
                    "action": "query",
                    "format": "json",
                    "formatversion": 2,
                    "generator": "search",
                    "gsrsearch": data.query,
                    "gsrlimit": 5,
                    "prop": "extracts|info",
                    "inprop": "url",
                    "exintro": 1,
                    "explaintext": 1,
                    "exchars": 1200,
                    "exlimit": 5,
                },
            )
            time.sleep(SECONDS_BETWEEN_REQUESTS)
        response.raise_for_status()
        pages = response.json().get("query", {}).get("pages", [])
        pages.sort(key=lambda page: page.get("index", 99))
        return {
            "results": [
                {"title": p["title"], "url": p.get("fullurl"), "excerpt": p.get("extract", "")}
                for p in pages
            ]
        }

    return search


def search_fixture(data: SearchInput, _context: Any) -> dict[str, Any]:
    """Made-up results for fake mode, so nothing leaves the computer."""
    return {
        "results": [
            {
                "title": f"Example page about {data.query}",
                "url": "https://example.com/fixture",
                "excerpt": f"Made-up text about {data.query}, for testing.",
            }
        ]
    }
