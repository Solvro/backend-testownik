import math
from functools import cache

from tiktoken import Encoding, get_encoding

from .errors import QuizGenerationUnavailable

# o200k_base is the tokenizer of current OpenAI models. Counts only size the
# chunks and the quota estimate, so they need not match the provider exactly.
ENCODING_NAME = "o200k_base"

MAX_TOKENS = 8000
SLICE_TOKENS = 7000
TOKEN_OVERLAP = 300
OVERLAP_BLOCKS = 1
# Blocks are joined with a blank line, which costs a token of its own.
SEPARATOR_TOKENS = 1
# A chunk is not split into pieces shorter than this: they would hold too little to ask about.
MIN_SPLIT_TOKENS = 100


@cache
def _load_encoding() -> Encoding:
    # Loaded on first use, not at import, so URL loading never touches the network.
    return get_encoding(ENCODING_NAME)


def _encoding() -> Encoding:
    try:
        return _load_encoding()
    except Exception as error:  # tiktoken downloads the encoding on a cold cache.
        raise QuizGenerationUnavailable(
            "tokenizer_unavailable", "Quiz generation is temporarily unavailable."
        ) from error


def count_tokens(text: str) -> int:
    # Uploaded text is data: special-token literals such as <|endoftext|> are ordinary text here.
    return len(_encoding().encode_ordinary(text))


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

            encoded = enc.encode_ordinary(block)
            step = SLICE_TOKENS - TOKEN_OVERLAP

            # Stop before a final slice that would lie entirely inside the previous overlap.
            for i in range(0, max(len(encoded) - TOKEN_OVERLAP, 1), step):
                chunks.append(enc.decode(encoded[i : i + SLICE_TOKENS]))

            continue

        # block over limit, start new chunk
        if current_tokens + SEPARATOR_TOKENS + block_tokens > MAX_TOKENS:
            if current_chunk:
                chunks.append("\n\n".join(current_chunk))

            # start new chunk with overlap
            overlap = current_chunk[-OVERLAP_BLOCKS:] if OVERLAP_BLOCKS > 0 else []

            candidate_chunk = overlap + [block]
            candidate_tokens = sum(count_tokens(b) + SEPARATOR_TOKENS for b in candidate_chunk)

            if candidate_tokens > MAX_TOKENS:
                # if overlap + block exceeds limit, start new chunk with only block
                current_chunk = [block]
                current_tokens = block_tokens
            else:
                current_chunk = candidate_chunk
                current_tokens = candidate_tokens

        else:
            current_chunk.append(block)
            current_tokens += block_tokens + SEPARATOR_TOKENS

    if current_chunk:
        chunks.append("\n\n".join(current_chunk))

    return chunks


def _split_in_two(text: str) -> tuple[str, str]:
    """Cut the text near its middle, at a paragraph, line, sentence or word end when there is one."""
    quarter = len(text) // 4
    for separator in ("\n\n", "\n", ". ", " "):
        cut = text.rfind(separator, quarter, len(text) // 2 + 1)
        if cut == -1:
            cut = text.find(separator, len(text) // 2, len(text) - quarter)
        if cut != -1:
            cut += len(separator)
            break
    else:
        cut = len(text) // 2
    return text[:cut].strip(), text[cut:].strip()


def _split_for_calls(documents: list[list[str]], calls: int) -> list[list[str]]:
    """Halve the longest chunks until there is one for each call, so calls do not repeat each other."""
    sized = [[(count_tokens(chunk), chunk) for chunk in chunks] for chunks in documents]
    while sum(map(len, sized)) < calls:
        tokens, document, position = max(
            (chunk[0], document, position)
            for document, chunks in enumerate(sized)
            for position, chunk in enumerate(chunks)
        )
        halves = _split_in_two(sized[document][position][1])
        if tokens < 2 * MIN_SPLIT_TOKENS or not all(halves):
            break
        sized[document][position : position + 1] = [(count_tokens(half), half) for half in halves]
    return [[chunk for _, chunk in chunks] for chunks in sized]


def _spread(size: int, picks: int) -> list[int]:
    """``picks`` indexes spread evenly over ``range(size)``."""
    if picks == 1:
        return [0]
    return [round(position * (size - 1) / (picks - 1)) for position in range(picks)]


def _calls_per_document(sizes: list[int], calls: int) -> list[int]:
    """Share the calls by document length, after giving every document one if there are enough."""
    if calls < len(sizes):
        picked = set(_spread(len(sizes), calls))
        return [int(index in picked) for index in range(len(sizes))]
    shares = [1] * len(sizes)
    for _ in range(calls - len(sizes)):
        open_documents = [index for index, size in enumerate(sizes) if shares[index] < size]
        shares[max(open_documents, key=lambda index: sizes[index] / shares[index])] += 1
    return shares


def plan_chunks(
    documents: list[list[str]], question_count: int, max_calls: int, max_questions_per_call: int
) -> list[tuple[str, int]]:
    """Pick the chunks to send and how many questions each should produce.

    ``documents`` holds the chunks of each document. At most ``max_calls`` chunks
    are used: every document gets one when the numbers allow it, and the rest are
    spread evenly through each document, so a long PDF is not covered only by its
    first pages. No call is asked for more questions than fit its output; a text
    too short to split into enough calls yields fewer questions than requested.
    """
    documents = [chunks for chunks in documents if chunks]
    if not documents or question_count <= 0 or max_calls <= 0:
        return []
    documents = _split_for_calls(documents, min(max_calls, math.ceil(question_count / max_questions_per_call)))
    sizes = [len(chunks) for chunks in documents]
    calls = min(sum(sizes), question_count, max_calls)
    picked = [
        chunks[index]
        for chunks, share in zip(documents, _calls_per_document(sizes, calls), strict=True)
        if share
        for index in _spread(len(chunks), share)
    ]
    base, leftovers = divmod(question_count, calls)
    return [
        (chunk, min(max_questions_per_call, base + (1 if position < leftovers else 0)))
        for position, chunk in enumerate(picked)
    ]
