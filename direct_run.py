"""Matrix controls for a verified, unencrypted two-member conversation."""
import json
import time
from urllib.parse import quote, urlencode

from runtime_observability import event


class DirectRun:
    def __init__(self, client, msg, run, receipts):
        self.client, self.run, self.receipts = client, run, receipts
        self.room, self.sender, self.own = msg["room_id"], msg["sender"], msg["_direct_agent"]
        self.path = "/_matrix/client/v3/rooms/" + quote(self.room, safe="")
        self.seen = set()
        self.next_poll = 0
        self.key = "run/" + run
        if not self.private():
            raise PermissionError("direct room membership changed")
        query = urlencode({"timeout": 0, "filter": json.dumps(
            {"room": {"rooms": [self.room], "timeline": {"limit": 0}}})})
        self.cursor = client.request("GET", "/_matrix/client/v3/sync?" + query)["next_batch"]
        self.persist("unavailable")
        self.publish("running")

    def private(self):
        return self.own != self.sender and set(self.client.request(
            "GET", self.path + "/joined_members")["joined"]) == {self.own, self.sender}

    def card(self, status):
        return {"msgtype": "m.notice", "body": status, "org.agentteams.progress_only": True,
                "com.agentteams.execution": dict(run_id=self.run, message_run_id=self.run, status=status,
                                                 capabilities=["stop", "steer"])}

    def persist(self, status):
        self.receipts.save_waiter(self.key, self.own, self.room, self.card(status), status)

    def publish(self, status):
        self.client.send_content(self.room, self.card(status), "agy/" + self.key + "/" + status)

    def poll(self, *, force=False):
        if not force and time.monotonic() < self.next_poll:
            return []
        self.next_poll = time.monotonic() + .5
        query = urlencode({"from": self.cursor, "limit": 20, "dir": "f",
                           "filter": json.dumps({"types": ["m.room.message"], "senders": [self.sender]})})
        controls = []
        try:
            page = self.client.request("GET", self.path + "/messages?" + query)
            if page["chunk"] and not self.private():
                raise PermissionError("direct room membership changed")
            for item in page["chunk"]:
                content, source = item.get("content"), item.get("event_id")
                if (item.get("sender") != self.sender or item.get("room_id", self.room) != self.room
                        or item.get("type") != "m.room.message" or not isinstance(content, dict)
                        or not isinstance(source, str) or not source.startswith("$") or source in self.seen
                        or (item.get("unsigned") or {}).get("redacted_because") is not None
                        or any(k in content for k in ("m.new_content", "com.agentteams.answer", "org.agentteams.approval"))):
                    continue
                target = content.get("com.agentteams.control")
                if (not isinstance(target, dict) or target.get("run_id") != self.run
                        or target.get("agent_id") != self.own):
                    continue
                action, body = target.get("action"), content.get("body")
                if action == "stop" or (action == "steer" and content.get("msgtype") == "m.text"
                                        and isinstance(body, str) and body.strip()):
                    controls.append(dict(sender=self.sender, event_id=source, action=action, body=body))
                    self.seen.add(source)
            self.cursor = page.get("end") or self.cursor
        except PermissionError:
            raise
        except (ValueError, KeyError, RuntimeError, OSError, TypeError):
            event("antigravity.control_poll_deferred")
        return controls

    def settle(self, control, status, reason=""):
        # The direct protocol acknowledges via the run, without a group ledger.
        pass

    def close(self, status):
        self.persist(status)
        try:
            self.publish(status)
        except Exception:
            self.receipts.retired.add(self.key)
            event("antigravity.control_close_deferred")
        else:
            self.receipts.clear_waiter(self.key)
