"""Post endpoints: details, media, replies, parent posts, related threads
and id resolution.

`post` is the numeric post id from refs.resolve_post (a shortcode, numeric
id or threads.com post link — the shortcode decodes to the id locally).

Details, media and related come from the logged-out GraphQL. Replies and
parent posts do NOT: logged out, BarcelonaPostPageDownwardQuery and
UpwardQuery answer `direct_replies` / `containing_thread` as null, while the
post page itself is server-rendered with both preloaded (~10 direct
replies, the author's self-thread, pinned replies, the chain of parent
posts). So those two read the page (`/t/<code>`, which redirects to the
canonical `/@user/post/<code>`). The paging query behind the page's
end_cursor (BarcelonaPostPageDirectRepliesRefetchQuery) is null logged out
too, so there is no cursor to hand out.

Replies therefore merge the page's reply-list variants (the site's own
?sort_order= / ?filter_type= links, probed 2026-09-28):
  default              top replies, ~10
  filter unreplied_to  top replies the author has not answered, ~30 — the
                       default list extended in the same order, minus any
                       reply the author answered (the default page has those)
  sort recent          newest ~10, disjoint from top on busy posts
That is ~30-40 distinct replies on a post with hundreds, vs 9 from the
default page alone. Other sorts (recent_with_ranking, top_liked_with_ranking,
hybrid) preload nothing logged out; people_you_follow = the default.
"""
from . import parsers as P
from . import refs
from .fetch import ThreadsNotFound, ThreadsUpstreamError, graphql, run_parallel
from .ssr import load

RELATED_OWNER_POSTS = 10
DOWNWARD = "BarcelonaPostPageDownwardQuery"
EXTRA_REPLY_PAGES = ("?filter_type=unreplied_to", "?sort_order=recent")


def _target(post):
    data = graphql("BarcelonaPostPageTargetQuery", postID=post)
    media = data.get("media")
    if not isinstance(media, dict) or not media.get("pk"):
        raise ThreadsNotFound(f"post {refs.id_to_code(post)} not found")
    return media


def get_details(post):
    """One post with everything: text, stats, media, link preview, quoted /
    reposted / embedded post, mentions, links, topic, music."""
    return P.post(_target(post))


def get_media(post):
    """Every image size and video rendition of the post's media (each
    carousel slide separately), for downloading."""
    return P.post_media(_target(post))


def resolve(post):
    """Shortcode <-> numeric id, with the canonical link and the author."""
    raw = _target(post)
    parsed = P.post(raw)
    return {
        "id": parsed["id"],
        "code": parsed["code"],
        "link": parsed["link"],
        "author": parsed["author"],
        "published_at": parsed["published_at"],
    }


def get_related(post):
    """Threads the site recommends under the post, plus more threads from
    the same author. (relatedPosts.trending_threads is always null logged
    out and is not exposed.)"""
    raw = _target(post)
    owner = P.to_id((raw.get("user") or {}).get("pk")) if isinstance(raw.get("user"), dict) else None
    data = graphql("BarcelonaLoggedOutRelatedPostsQuery", targetPostID=post, ownerID=owner,
                   ownerPostsCount=RELATED_OWNER_POSTS, relatedPostIgids=None,
                   skipOwnerThreads=owner is None, skipRelatedPosts=False, trendingKeyword=None)
    related = P.threads_list((data.get("relatedPosts") or {}).get("threads"))
    from_author = P.threads_list((data.get("ownerThreads") or {}).get("edges"))
    from_author = [t for t in from_author if t["posts"] and t["posts"][0]["id"] != post]
    return {
        "post_id": post,
        "related_thread_count": len(related),
        "related_threads": related,
        "author_thread_count": len(from_author),
        "author_threads": from_author,
    }


def _page(post, query="", required=("BarcelonaPostPageTargetQuery",)):
    code = refs.id_to_code(post)
    data, _ = load(f"/t/{code}{query}", label=f"post {code}", required=required)
    target = (data.get("BarcelonaPostPageTargetQuery") or {}).get("media")
    if not isinstance(target, dict) or not target.get("pk"):
        raise ThreadsNotFound(f"post {code} not found")
    return data, target


def _downward(data):
    return ((data.get(DOWNWARD) or {}).get("media") or {}).get("text_post_app_info") or {}


def _reply_threads(connection):
    out = []
    for edge in (connection or {}).get("edges") or []:
        posts = P.thread_view_posts((edge or {}).get("node"))
        if posts:
            out.append({"id": posts[0]["id"], "posts": posts, "parent_post_unavailable_reason": None})
    return out


def _extra_replies(post, query):
    """One more reply-list variant of the page -> its direct_replies
    connection, or None when it cannot be fetched (the default page already
    answered, so a failed variant only shortens the list)."""
    try:
        data, _ = _page(post, query, required=("BarcelonaPostPageTargetQuery", DOWNWARD))
    except ThreadsUpstreamError:
        return None
    # a variant that preloaded no reply list says nothing about has_more
    return _downward(data).get("direct_replies") or None


def get_replies(post):
    """The post's direct replies as the page shows them logged out, each
    with the reply chain the site expands under it: the default page's top
    replies, then the rest of the "unreplied" top list, then the newest
    replies not already included (~30-40 on a busy post). Plus pinned
    replies and the author's self-thread continuation."""
    pages = run_parallel([lambda: _page(post, required=("BarcelonaPostPageTargetQuery", DOWNWARD))]
                         + [lambda q=q: _extra_replies(post, q) for q in EXTRA_REPLY_PAGES])
    data, target = pages[0]
    info = _downward(data)
    connections = [info.get("direct_replies") or {}] + [c for c in pages[1:] if c is not None]
    replies, seen = [], set()
    for connection in connections:
        for thread in _reply_threads(connection):
            if thread["id"] not in seen:
                seen.add(thread["id"])
                replies.append(thread)
    # every variant still had more -> more exist; one that ran out lists all it filters for
    has_more = all(P.page_info(c)[1] for c in connections)
    parsed = P.post(target)
    return {
        "post": parsed,
        "reply_count": (parsed.get("stats") or {}).get("reply_count"),
        "returned_reply_count": len(replies),
        "replies": replies,
        "pinned_replies": _reply_threads(info.get("pinned_replies")),
        "self_thread": P.thread_view_posts(info.get("self_thread")),
        "has_more": has_more,
        "has_unavailable_replies": P.to_bool(info.get("has_unavailable_replies")),
    }


def get_parent_posts(post):
    """For a reply: the chain of posts above it, root post first."""
    data, target = _page(post)
    info = ((data.get("BarcelonaPostPageUpwardQuery") or {}).get("media") or {}).get("text_post_app_info") or {}
    parents = P.thread_view_posts(info.get("containing_thread"))
    parents = [p for p in parents if p["id"] != post]
    return {
        "post": P.post(target),
        "reply_level": P.to_int(info.get("reply_level")),
        "parent_post_count": len(parents),
        "parent_posts": parents,
    }

