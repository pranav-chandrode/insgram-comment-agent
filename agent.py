import sys
import json
import os
from datetime import datetime
from pathlib import Path
import requests
from dotenv import load_dotenv

load_dotenv()

GRAPH_API_BASE = "https://graph.facebook.com/v27.0"
ACCESS_TOKEN = os.getenv("IG_ACCESS_TOKEN")
IG_USER_ID = os.getenv("IG_USER_ID")
IG_USERNAME = os.getenv("IG_USERNAME", "iamai487").lower()
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434/api/chat")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "gemma4:12b")

DRAFTS_FILE = Path("pending_replies.json")
STATE_FILE = Path("replied_comments.json")
RULESET_FILE = Path("ruleset.md")

DEFAULT_SYSTEM_PROMPT = (
    "You are replying to comments on your own Instagram Creator account. "
    "Keep replies natural, warm, concise (1-2 sentences max), and relevant to the "
    "post context and comment. Never use hashtags or robotic corporate phrasing."
)


def load_ruleset() -> str:
    if RULESET_FILE.exists():
        content = RULESET_FILE.read_text(encoding="utf-8").strip()
        if content:
            return content
    print(f"[Warning] '{RULESET_FILE}' not found or empty. Using default prompt.")
    return DEFAULT_SYSTEM_PROMPT


def load_replied_ids() -> set[str]:
    if STATE_FILE.exists():
        return set(json.loads(STATE_FILE.read_text()))
    return set()


def save_replied_ids(replied_ids: set[str]) -> None:
    STATE_FILE.write_text(json.dumps(sorted(replied_ids), indent=2))


def get_recent_media(limit: int = 5) -> list[dict]:
    url = f"{GRAPH_API_BASE}/{IG_USER_ID}/media"
    params = {
        "fields": "id,caption,timestamp,permalink,media_type,media_product_type,like_count,comments_count",
        "limit": limit,
        "access_token": ACCESS_TOKEN,
    }
    resp = requests.get(url, params=params, timeout=15)
    resp.raise_for_status()
    return resp.json().get("data", [])


def select_target_post(media_list: list[dict]) -> dict:
    print("\n================ 5 MOST RECENT POSTS ================")
    for idx, media in enumerate(media_list, start=1):
        dt_raw = media.get("timestamp", "")
        try:
            dt_fmt = datetime.fromisoformat(dt_raw.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M UTC")
        except ValueError:
            dt_fmt = dt_raw

        m_type = media.get("media_product_type") or media.get("media_type", "POST")
        likes = media.get("like_count", "N/A")
        comments_cnt = media.get("comments_count", "N/A")
        permalink = media.get("permalink", "")
        full_caption = (media.get("caption") or "(No caption)").strip()
        preview_caption = (full_caption[:140] + "...") if len(full_caption) > 140 else full_caption

        print(f"\n[{idx}] {m_type} | Posted: {dt_fmt}")
        print(f"    Stats:   {likes} likes | {comments_cnt} comments")
        print(f"    Link:    {permalink}")
        print(f"    Caption: {preview_caption}")
    print("\n=====================================================")

    while True:
        choice = input(f"Select post number (1-{len(media_list)}): ").strip()
        if choice.isdigit() and 1 <= int(choice) <= len(media_list):
            return media_list[int(choice) - 1]
        print("Invalid selection. Enter a number between 1 and", len(media_list))


def get_comments(media_id: str) -> list[dict]:
    url = f"{GRAPH_API_BASE}/{media_id}/comments"
    params = {
        "fields": "id,text,username,timestamp,replies{id,text,username}",
        "access_token": ACCESS_TOKEN,
    }
    resp = requests.get(url, params=params, timeout=15)
    resp.raise_for_status()
    return resp.json().get("data", [])


def generate_reply(system_prompt: str, post_caption: str, commenter: str, comment_text: str) -> str:
    user_prompt = (
        f"Post caption: {post_caption or '(No caption)'}\n"
        f"Comment from @{commenter}: {comment_text}\n\n"
        "Write only the reply text:"
    )

    payload = {
        "model": OLLAMA_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "stream": False,
        "options": {"temperature": 0.7},
    }
    resp = requests.post(OLLAMA_URL, json=payload, timeout=60)
    resp.raise_for_status()
    return resp.json()["message"]["content"].strip().strip('"')


def post_reply(comment_id: str, reply_text: str) -> dict:
    url = f"{GRAPH_API_BASE}/{comment_id}/replies"
    data = {
        "message": reply_text,
        "access_token": ACCESS_TOKEN,
    }
    resp = requests.post(url, data=data, timeout=15)
    resp.raise_for_status()
    return resp.json()


def already_replied_on_ig(comment: dict) -> bool:
    replies = comment.get("replies", {}).get("data", [])
    return any(r.get("username", "").lower() == IG_USERNAME for r in replies)


def draft_replies_for_post(target_media: dict, replied_ids: set[str], system_prompt: str) -> list[dict]:
    media_id = target_media["id"]
    caption = target_media.get("caption", "")
    comments = get_comments(media_id)
    print(f"\nFetched {len(comments)} top-level comments on post {media_id}...")

    drafts = []
    for comment in comments:
        cid = comment["id"]
        author = comment.get("username", "unknown")
        text = comment.get("text", "").strip()

        if not text or author.lower() == IG_USERNAME:
            continue
        if cid in replied_ids or already_replied_on_ig(comment):
            replied_ids.add(cid)
            continue

        print(f"Generating draft for @{author}: {text}")
        reply_text = generate_reply(system_prompt, caption, author, text)
        drafts.append(
            {
                "comment_id": cid,
                "commenter": author,
                "comment_text": text,
                "proposed_reply": reply_text,
                "approve": True,
            }
        )

    save_replied_ids(replied_ids)
    payload = {
        "post_id": media_id,
        "post_permalink": target_media.get("permalink", ""),
        "post_caption": caption,
        "generated_at": datetime.now().isoformat(),
        "drafts": drafts,
    }
    DRAFTS_FILE.write_text(json.dumps(payload, indent=2, ensure_ascii=False))
    return drafts


def publish_approved_drafts(replied_ids: set[str]) -> None:
    if not DRAFTS_FILE.exists():
        print(f"No {DRAFTS_FILE} found.")
        return

    payload = json.loads(DRAFTS_FILE.read_text())
    drafts = payload.get("drafts", [])
    approved = [d for d in drafts if d.get("approve") is True and d["comment_id"] not in replied_ids]

    if not approved:
        print("No approved pending drafts to publish.")
        return

    print(f"\nPublishing {len(approved)} approved replies...")
    for item in approved:
        cid = item["comment_id"]
        reply_text = item["proposed_reply"].strip()
        if not reply_text:
            continue

        res = post_reply(cid, reply_text)
        print(f"[Published] @{item['commenter']} -> \"{reply_text}\" (Reply ID: {res.get('id')})")
        replied_ids.add(cid)
        save_replied_ids(replied_ids)


if __name__ == "__main__":
    if not ACCESS_TOKEN or not IG_USER_ID:
        raise SystemExit("Missing IG_ACCESS_TOKEN or IG_USER_ID in .env")

    state = load_replied_ids()

    # Publish directly from existing pending_replies.json when --publish is passed
    if "--publish" in sys.argv:
        publish_approved_drafts(state)
        raise SystemExit(0)

    system_prompt = load_ruleset()
    print(f"Loaded ruleset from '{RULESET_FILE}' ({len(system_prompt)} chars).")

    recent_posts = get_recent_media(limit=5)
    if not recent_posts:
        raise SystemExit("No posts found on this Instagram account.")

    selected_post = select_target_post(recent_posts)
    drafts = draft_replies_for_post(selected_post, state, system_prompt)

    if not drafts:
        print("\nNo new unanswered comments found on this post.")
        raise SystemExit(0)

    print(f"\nSaved {len(drafts)} draft replies to '{DRAFTS_FILE}'.")
    print("Nothing has been posted yet.")
    print(f"You can open '{DRAFTS_FILE}' now to edit 'proposed_reply' text or set 'approve': false on any comment.")

    confirm = input("\nType 'PUBLISH' to post all approved replies now (or anything else to exit): ").strip().upper()
    if confirm == "PUBLISH":
        publish_approved_drafts(state)
    else:
        print(f"Exited without publishing. Drafts remain saved in '{DRAFTS_FILE}'.")