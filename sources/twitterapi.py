"""
    X timeline source for war-alert.

    Environment variables:
        TWITTER_PROVIDER — set to blipbird to select its fixed host.
        BLIPBIRD_API_KEY — separate key for Blipbird.
        TWITTERAPI_KEY — original provider key.
        TWITTERAPI_BASE_URL — override API host (default api.twitterapi.io).

    Usernames are listed in war-alert.yml under twitter.usernames.

    Each poll calls GET /twitter/user/last_tweets per handle (first page,
    up to 20 tweets, replies excluded). Tweets pass through
    news_processors(): ProcessorUnique dedup, then ProcessorClassification.

    Structured logs (source TwitterAPI):
        info — startup config (usernames, base_url), fetch complete
            (username count, tweet count).
        error — fetch/parse failures per username.
        debug — empty tweet list in API response.
"""

import json
import logging
import os
import time
from typing import Any

import requests

import config
from processors.base import Content, Processor
from processors.classify import news_processors
from sources.base import Source

DEFAULT_BASE_URL = "https://api.twitterapi.io"
REQUEST_TIMEOUT = 30


class Tweet(Content):
    """
        A class to represent a tweet.
    """
    def __init__(self, title, description, pubDate, link):
        """
            Initialize a tweet.
        """
        self.title = title
        self.description = description
        self.pubDate = pubDate
        self.link = link

    def __str__(self) -> str:
        """
            Return a string representation of a tweet.
        """
        if self.description is None:
            return self.title
        if self.title is None:
            return self.description
        return f"{self.title}: {self.description}"


def _timeline_config() -> tuple[str, str]:
    """Read the timeline host and key together."""
    # Never send a Blipbird key to an old host override.
    if os.environ.get("TWITTER_PROVIDER") == "blipbird":
        key = os.getenv("BLIPBIRD_API_KEY", "").strip()
        return "https://api.blipbird.com", key

    # Keep custom hosts available for existing installations.
    host = os.getenv("TWITTERAPI_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    return host, os.getenv("TWITTERAPI_KEY", "")


def timeline_enabled() -> bool:
    """Enable polling only with a key for the selected service."""
    return bool(_timeline_config()[1])


def _usernames() -> list[str]:
    return config.twitter_usernames()


def _log(
    logger: logging.Logger,
    payload: dict,
    level: int = logging.INFO,
) -> None:
    payload.setdefault(
        "time",
        time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
    )
    logger.log(level, json.dumps(payload, ensure_ascii=False))


def _author_title(author: dict[str, Any]) -> str:
    name = author.get("name") or author.get("userName") or "Unknown"
    username = author.get("userName") or "unknown"
    return f"{name} (@{username})"


def _prepare_tweet(
    raw: dict[str, Any],
    username: str,
    logger: logging.Logger,
) -> Tweet | None:
    """
        Build a Tweet from one API item or log a parse error.
    """
    text = raw.get("text")
    if text is None or not isinstance(text, str):
        _log(logger, {
            "source": "TwitterAPI",
            "msg": "Error parsing tweet item",
            "username": username,
            "reason": "missing text",
            "tweet_id": raw.get("id"),
        }, level=logging.ERROR)
        return None

    author = raw.get("author")
    if not isinstance(author, dict):
        _log(logger, {
            "source": "TwitterAPI",
            "msg": "Error parsing tweet item",
            "username": username,
            "reason": "missing author",
            "tweet_id": raw.get("id"),
        }, level=logging.ERROR)
        return None

    link = raw.get("url")
    if link is None or not isinstance(link, str):
        link = ""

    pub_date = raw.get("createdAt")
    if pub_date is None or not isinstance(pub_date, str):
        pub_date = time.strftime(
            "%Y-%m-%dT%H:%M:%S",
            time.localtime(),
        )

    return Tweet(
        _author_title(author),
        text,
        pub_date,
        link,
    )


def _extract_tweets(payload: dict) -> list | None:
    """
        Read tweets from either nested or flat API response shapes.
    """
    data = payload.get("data")
    if isinstance(data, dict):
        tweets = data.get("tweets")
        if isinstance(tweets, list):
            return tweets
    tweets = payload.get("tweets")
    if isinstance(tweets, list):
        return tweets
    return None


class SourceTwitterAPI(Source):
    """
        A class to represent the twitterapi.io source.
    """
    def __init__(self, logger: logging.Logger):
        """
            Initialize the TwitterAPI source.
        """
        self.logger = logger
        # Keep the selected key paired with its host for the whole poll.
        self.base_url, self._key = _timeline_config()

    def processors(self) -> list[Processor]:
        """
            Return a list of processors.
        """
        return news_processors()

    def fetch(self, logger) -> list[Tweet]:
        """
            Return tweets from configured usernames (first page, up to 20 each).
        """
        # A direct caller may bypass the source registration check.
        if not self._key:
            return []

        usernames = _usernames()
        _log(self.logger, {
            "source": "TwitterAPI",
            "usernames": usernames,
            "base_url": self.base_url,
        })

        items: list[Tweet] = []
        for username in usernames:
            items.extend(self._fetch_username(username))

        _log(self.logger, {
            "source": "TwitterAPI",
            "msg": "TwitterAPI fetch complete",
            "usernames": len(usernames),
            "tweets": len(items),
        })
        return items

    def _fetch_username(self, username: str) -> list[Tweet]:
        """
            Fetch the latest tweets for one username.
        """
        url = f"{self.base_url}/twitter/user/last_tweets"
        params = {
            "userName": username,
            "includeReplies": "false",
        }

        try:
            response = requests.get(
                url,
                headers={"x-api-key": self._key},
                allow_redirects=False,
                params=params,
                timeout=REQUEST_TIMEOUT,
            )
        except Exception as e:
            _log(self.logger, {
                "source": "TwitterAPI",
                "msg": "Error fetching tweets",
                "username": username,
                "exception": str(e),
            }, level=logging.ERROR)
            return []

        if response.status_code != 200:
            _log(self.logger, {
                "source": "TwitterAPI",
                "msg": "Error fetching tweets",
                "username": username,
                "status": response.status_code,
                "response": response.text,
            }, level=logging.ERROR)
            return []

        try:
            payload = response.json()
        except Exception as e:
            _log(self.logger, {
                "source": "TwitterAPI",
                "msg": "Error parsing tweets response",
                "username": username,
                "exception": str(e),
            }, level=logging.ERROR)
            return []

        if payload.get("status") == "error":
            _log(self.logger, {
                "source": "TwitterAPI",
                "msg": "Error fetching tweets",
                "username": username,
                "api_message": (
                    payload.get("msg") or payload.get("message")
                ),
            }, level=logging.ERROR)
            return []

        tweets = _extract_tweets(payload)
        if tweets is None:
            _log(self.logger, {
                "source": "TwitterAPI",
                "msg": "No tweets in API response",
                "username": username,
            }, level=logging.DEBUG)
            return []

        items: list[Tweet] = []
        for raw in tweets:
            if not isinstance(raw, dict):
                continue
            tweet = _prepare_tweet(raw, username, self.logger)
            if tweet is not None:
                items.append(tweet)
        return items
