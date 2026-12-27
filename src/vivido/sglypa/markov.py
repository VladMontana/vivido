import random
import re

from vivido.connector import redis_manager
from vivido.sglypa.storage import MEMORY_TTL_SECONDS

END_TOKEN = "\x00END"
MAX_TOKEN_LENGTH = 40
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[a-zа-яё0-9]+(?:-[a-zа-яё0-9]+)*", re.IGNORECASE)


def tokenize_text(text: str) -> list[str]:
    """Разбивает текст на нормализованные токены для цепи Маркова."""
    stripped = text.strip()
    if not stripped or stripped.startswith("/"):
        return []
    without_urls = _URL_RE.sub(" ", stripped)
    return [
        tok.lower()
        for tok in _TOKEN_RE.findall(without_urls)
        if len(tok) <= MAX_TOKEN_LENGTH
    ]


async def learn_message(chat_id: int, text: str) -> bool:
    """Обучает цепь Маркова для указанного чата на одном текстовом сообщении."""
    tokens = tokenize_text(text)
    if not tokens or len(tokens) > 200:
        return False

    await redis_manager.sadd(
        f"sglypa:{chat_id}:starts", tokens[0], ttl_seconds=MEMORY_TTL_SECONDS
    )

    transitions: list[tuple[str, str, int]] = []
    for i, token in enumerate(tokens):
        next_tok = tokens[i + 1] if i + 1 < len(tokens) else END_TOKEN
        transitions.append((f"sglypa:{chat_id}:t1:{token}", next_tok, 1))

        if i + 1 < len(tokens):
            next_tok2 = tokens[i + 2] if i + 2 < len(tokens) else END_TOKEN
            transitions.append((f"sglypa:{chat_id}:t2:{token}\x1f{tokens[i + 1]}", next_tok2, 1))

    await redis_manager.hincrby_batch(transitions, ttl_seconds=MEMORY_TTL_SECONDS)
    return True


def _weighted_choice(counts: dict[str, str]) -> str:
    tokens = list(counts.keys())
    weights = [max(1, int(v)) for v in counts.values()]
    return random.choices(tokens, weights=weights, k=1)[0]


async def _pick_start_word(chat_id: int, seed_text: str | None) -> str | None:
    if seed_text:
        seed_tokens = tokenize_text(seed_text)
        random.shuffle(seed_tokens)
        for token in seed_tokens[:5]:
            if await redis_manager.hgetall(f"sglypa:{chat_id}:t1:{token}"):
                return token

    starts = await redis_manager.srandmember(f"sglypa:{chat_id}:starts", count=1)
    return starts[0] if starts else None


async def generate_phrase(
    chat_id: int,
    seed_text: str | None = None,
    max_words: int = 22,
) -> str | None:
    """Генерирует фразу по цепи Маркова для чата (порядок 2 с откатом к 1)."""
    first_word = await _pick_start_word(chat_id, seed_text)
    if not first_word:
        return None

    words = [first_word]
    for _ in range(max_words - 1):
        candidates: dict[str, str] = {}
        if len(words) >= 2:
            candidates = await redis_manager.hgetall(
                f"sglypa:{chat_id}:t2:{words[-2]}\x1f{words[-1]}"
            )
        if not candidates:
            candidates = await redis_manager.hgetall(f"sglypa:{chat_id}:t1:{words[-1]}")

        if not candidates:
            break

        next_word = _weighted_choice(candidates)
        if next_word == END_TOKEN:
            break
        words.append(next_word)

    phrase = " ".join(words).strip()
    if not phrase:
        return None
    return phrase[0].upper() + phrase[1:]
