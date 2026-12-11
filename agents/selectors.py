"""All X/Twitter DOM selectors live here.

X changes its markup periodically. When scraping breaks, this is the one file to fix.
"""

# X's web UI was rebuilt in Dec 2026: nearly every data-testid is gone and timelines are now
# virtualized <li data-index> rows of plain <article>s. Each selector below matches the new
# layout first and the old testid layout as a fallback, in case X serves the old UI again.
# The tweet-level extraction lives in agents/collector.py (_EXTRACT_JS).

# Login / session detection: the left nav's Profile link only renders when logged in.
PROFILE_LINK = 'nav a[aria-label="Profile"], [data-testid="AppTabBar_Profile_Link"]'

# Following list: one role="link" row per account, data-href="/handle".
USER_CELL = 'li[data-index] [role="link"][data-href], [data-testid="UserCell"]'

# Any post on a timeline or post page (quoted posts are <article>s nested inside these).
TWEET = 'article'

# URLs
BASE = "https://x.com"


def profile_url(handle: str) -> str:
    return f"{BASE}/{handle.lstrip('@')}"


def following_url(handle: str) -> str:
    return f"{BASE}/{handle.lstrip('@')}/following"


def with_replies_url(handle: str) -> str:
    return f"{BASE}/{handle.lstrip('@')}/with_replies"
