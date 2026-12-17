"""Short-lived, owner-bound public QA snapshots. Never cache policy text as authority."""
import re
from collections import OrderedDict
from dataclasses import dataclass
from secrets import token_urlsafe
from threading import Lock
from time import monotonic

from webapp.node_qa import canonical


@dataclass(frozen=True)
class Turn:
    user: str
    assistant: str = ''
    clauses: tuple = ()


def fit(turns, budget):
    """Keep user facts first. Spend remaining bytes on recent replies."""
    kept = []
    for turn in reversed(turns):
        cost = len(canonical(turn.user).encode()) + 8
        if cost > budget:
            break
        kept.append(turn)
        budget -= cost
    result = []
    for turn in kept:
        text = turn.assistant
        if len(canonical(text).encode()) > budget:
            text = text.encode()[:max(0, budget-6)].decode('utf8', errors='ignore')
            if len(canonical(text).encode()) > budget:
                text = ''
        budget -= len(canonical(text).encode())
        result.append(Turn(turn.user, text, turn.clauses))
    return tuple(reversed(result))


class Memory:
    def __init__(self, limit=512, ttl=1800):
        self.limit = limit
        self.ttl = ttl
        self.items = OrderedDict()
        self.lock = Lock()

    def recall(self, owner, key):
        with self.lock:
            while self.items and next(iter(self.items.values()))[0] <= monotonic():
                self.items.popitem(last=False)
            item = self.items.get(key)
            return item[2] if item and item[1] == owner else ()

    def save_question(self, owner, turns, question):
        return self._store(owner, turns, Turn(question))

    def save(self, owner, turns, question, event):
        cards = [part['question_card']['question'] for part in event.get('parts') or [event]
                 if (part.get('question_card') or {}).get('question')]
        answer = event.get('answer') or ''
        text = '\n'.join([answer, *(q for q in cards if q not in answer)])
        # Source numbers are local to a single retrieval and will be reassigned.
        text = re.sub(r'\[S\d+\]', '', text)
        clauses = []
        if event['status'] == 'answerable':
            for node in event.get('citations', []):
                clauses.extend(node.get('source_clause_ids') or [node.get('clause_id')])
        return self._store(owner, turns, Turn(question, text, tuple(dict.fromkeys(filter(None, clauses)))))

    def _store(self, owner, turns, turn):
        snapshot = fit((*turns, turn), 24000)
        key = token_urlsafe(24)
        with self.lock:
            self.items[key] = (monotonic() + self.ttl, owner, snapshot)
            if len(self.items) > self.limit:
                self.items.popitem(last=False)
        return key


memory = Memory()
