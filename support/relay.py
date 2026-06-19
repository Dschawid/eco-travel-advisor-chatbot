"""In-memory relay between the traveller's chat page and the agent console.

Polling, not websockets: the frontend already speaks plain REST to Rasa, and
after the rasa-webchat socket.io trouble keeping everything on polling means
nothing to version-clash and it's debuggable with curl. 2-second polls sit well
inside the 3-second latency budget.

Flow:
  1. Rasa's action_human_handover POSTs a context packet to /handover - the
     conversation lands in the agent queue with slots + transcript.
  2. The traveller's page swaps its composer from Rasa to this relay and polls
     /messages/<id> for agent replies.
  3. The agent console polls /conversations, claims one, reads the packed
     context (so the user never repeats themselves), and chats.
  4. /close ends the session and tells the traveller they're back with the bot.

State is in memory by design - matches the GDPR stance (nothing outlives the
session) and the assignment scope. Routes note what production would harden.
"""

import itertools
import threading
import time

from flask import Flask, jsonify, request
from flask_cors import CORS

app = Flask(__name__)
# chat page and agent console live on a different origin (nginx :3000 / file://)
# than this relay (:5056), so CORS is needed
CORS(app)

_LOCK = threading.Lock()
_CONVERSATIONS: dict = {}


def _conv(cid: str) -> dict:
    """Fetch-or-create a conversation record. Caller must hold the lock."""
    if cid not in _CONVERSATIONS:
        _CONVERSATIONS[cid] = {
            "id": cid,
            "status": "waiting",          # waiting -> active -> closed
            "created_at": time.time(),
            "slots": {},
            "transcript": [],             # bot-phase history from the packet
            "rich_transcript": [],        # full client transcript incl. buttons
            "messages": [],               # live-phase messages
            "next_seq": itertools.count(),
        }
    return _CONVERSATIONS[cid]


@app.post("/handover")
def handover():
    """Receive the full context packet from Rasa's handover action.
    Production: authenticate with a shared-secret header.
    """
    packet = request.get_json(force=True) or {}
    cid = packet.get("conversation_id")
    if not cid:
        return jsonify({"error": "conversation_id required"}), 400
    with _LOCK:
        conv = _conv(cid)
        conv["slots"] = packet.get("slots", {})
        conv["transcript"] = packet.get("transcript", [])
        if conv["status"] == "closed":
            conv["status"] = "waiting"   # re-open on a fresh escalation
    return jsonify({"ok": True, "status": "queued"})


@app.get("/conversations")
def conversations():
    """Queue for the agent console: light summaries, waiting-first, so the
    sidebar renders without pulling full transcripts."""
    with _LOCK:
        summary = [
            {
                "id": c["id"],
                "status": c["status"],
                "created_at": c["created_at"],
                "destination": (c["slots"] or {}).get("destination"),
                "waiting_messages": len(c["messages"]),
            }
            for c in _CONVERSATIONS.values()
            if c["status"] != "closed"
        ]
    summary.sort(key=lambda c: (c["status"] != "waiting", c["created_at"]))
    return jsonify(summary)


@app.post("/transcript")
def transcript():
    """Full structured transcript from the traveller page - user/bot turns,
    buttons offered, card payloads. Richer than the action-server packet and is
    what the console renders. Posted on handover and after each live turn."""
    body = request.get_json(force=True) or {}
    cid = body.get("conversation_id")
    if not cid:
        return jsonify({"error": "conversation_id required"}), 400
    with _LOCK:
        conv = _conv(cid)
        conv["rich_transcript"] = body.get("transcript", [])
        if conv["status"] == "closed":
            conv["status"] = "waiting"
    return jsonify({"ok": True, "entries": len(conv["rich_transcript"])})


@app.get("/conversations/<cid>")
def conversation_detail(cid):
    """Full context for the agent - slots, bot-phase transcript, and rich client
    transcript - so the traveller never repeats themselves."""
    with _LOCK:
        conv = _CONVERSATIONS.get(cid)
        if not conv:
            return jsonify({"error": "not found"}), 404
        return jsonify({
            "id": conv["id"],
            "status": conv["status"],
            "slots": conv["slots"],
            "transcript": conv["transcript"],
            "rich_transcript": conv["rich_transcript"],
        })


@app.post("/conversations/<cid>/claim")
def claim(cid):
    with _LOCK:
        conv = _CONVERSATIONS.get(cid)
        if not conv:
            return jsonify({"error": "not found"}), 404
        conv["status"] = "active"
    return jsonify({"ok": True})


@app.post("/conversations/<cid>/close")
def close(cid):
    """Close the live session, leaving a system line both sides see."""
    with _LOCK:
        conv = _CONVERSATIONS.get(cid)
        if not conv:
            return jsonify({"error": "not found"}), 404
        conv["status"] = "closed"
        conv["messages"].append({
            "seq": next(conv["next_seq"]),
            "who": "system",
            "text": "The advisor has closed this session - you're back with the eco-bot. 🌿",
            "ts": time.time(),
        })
    return jsonify({"ok": True})


@app.post("/messages")
def post_message():
    """Both sides send through me: {conversation_id, who: user|agent, text}."""
    body = request.get_json(force=True) or {}
    cid, who, text = body.get("conversation_id"), body.get("who"), (body.get("text") or "").strip()
    if not cid or who not in ("user", "agent") or not text:
        return jsonify({"error": "conversation_id, who(user|agent), text required"}), 400
    with _LOCK:
        conv = _conv(cid)
        msg = {"seq": next(conv["next_seq"]), "who": who, "text": text, "ts": time.time()}
        conv["messages"].append(msg)
    return jsonify({"ok": True, "seq": msg["seq"]})


@app.get("/messages/<cid>")
def get_messages(cid):
    """Poll with ?since=<seq>; returns only newer messages - cheap enough that
    a 2s interval costs effectively nothing."""
    since = request.args.get("since", -1, type=int)
    with _LOCK:
        conv = _CONVERSATIONS.get(cid)
        if not conv:
            return jsonify({"status": "unknown", "messages": []})
        fresh = [m for m in conv["messages"] if m["seq"] > since]
        return jsonify({"status": conv["status"], "messages": fresh})


if __name__ == "__main__":
    # bind 0.0.0.0 so the Docker network can reach it (localhost:5056 locally)
    app.run(host="0.0.0.0", port=5056)
