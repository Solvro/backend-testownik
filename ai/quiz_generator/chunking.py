from functools import cache

from tiktoken import Encoding, get_encoding

# o200k_base is the tokenizer of current OpenAI models. Counts only size the
# chunks and the quota estimate, so they need not match the provider exactly.
ENCODING_NAME = "o200k_base"

MAX_TOKENS = 8000
SLICE_TOKENS = 7000
TOKEN_OVERLAP = 300
OVERLAP_BLOCKS = 1


@cache
def _encoding() -> Encoding:
    # Loaded on first use, not at import, so URL loading never touches the network.
    return get_encoding(ENCODING_NAME)


def count_tokens(text: str) -> int:
    return len(_encoding().encode(text))


def split_blocks(text: str) -> list[str]:
    return [block.strip() for block in text.replace("\r", "").split("\n\n") if block.strip()]


def chunk_by_tokens(blocks: list[str]) -> list[str]:
    enc = _encoding()
    chunks = []

    current_chunk = []
    current_tokens = 0

    for block in blocks:
        block_tokens = count_tokens(block)

        # block too big, slice it
        if block_tokens > MAX_TOKENS:
            if current_chunk:
                chunks.append("\n\n".join(current_chunk))
                current_chunk = []
                current_tokens = 0

            encoded = enc.encode(block)
            step = SLICE_TOKENS - TOKEN_OVERLAP

            for i in range(0, len(encoded), step):
                chunks.append(enc.decode(encoded[i : i + SLICE_TOKENS]))

            continue

        # block over limit, start new chunk
        if current_tokens + block_tokens > MAX_TOKENS:
            if current_chunk:
                chunks.append("\n\n".join(current_chunk))

            # start new chunk with overlap
            overlap = current_chunk[-OVERLAP_BLOCKS:] if OVERLAP_BLOCKS > 0 else []

            candidate_chunk = overlap + [block]
            candidate_tokens = sum(count_tokens(b) for b in candidate_chunk)

            if candidate_tokens > MAX_TOKENS:
                # if overlap + block exceeds limit, start new chunk with only block
                current_chunk = [block]
                current_tokens = block_tokens
            else:
                current_chunk = candidate_chunk
                current_tokens = candidate_tokens

        else:
            current_chunk.append(block)
            current_tokens += block_tokens

    if current_chunk:
        chunks.append("\n\n".join(current_chunk))

    return chunks


def plan_chunks(chunks: list[str], question_count: int, max_calls: int) -> list[tuple[str, int]]:
    """Pick the chunks to send and how many questions each should produce.

    At most ``max_calls`` chunks are used, spread evenly through the document so
    a long PDF is not covered only by its first pages.
    """
    calls = min(len(chunks), question_count, max_calls)
    if calls <= 0:
        return []
    if calls == 1:
        indexes = [0]
    else:
        last = len(chunks) - 1
        indexes = [round(position * last / (calls - 1)) for position in range(calls)]
    base, leftovers = divmod(question_count, calls)
    return [(chunks[index], base + (1 if position < leftovers else 0)) for position, index in enumerate(indexes)]
