import re
from datetime import datetime, timezone


# ============================================================
# SIMPLE RAG RETRIEVAL
# ============================================================

def _question_keywords(question: str):
    """
    Extract simple searchable words from the question.

    This is temporary retrieval logic.
    Later replace with embeddings/vector search.
    """

    words = re.findall(
        r"[a-zA-Z0-9]+",
        question.lower()
    )

    stop_words = {
        "the", "a", "an", "is", "are", "was", "were",
        "what", "why", "how", "when", "where", "which",
        "and", "or", "of", "to", "in", "on", "for",
        "with", "this", "that", "it", "can", "could",
        "would", "should", "do", "does", "did",
        "tell", "me", "about", "explain"
    }

    return [
        word
        for word in words
        if len(word) >= 3
        and word not in stop_words
    ]


async def retrieve_validated_cases(
    db,
    question: str,
    limit: int = 3
):
    """
    TEMPORARY RETRIEVAL ENGINE.

    REAL:
        Uses published Case Archive posts and legacy validated posts.

    TEMPORARY:
        Relevance ranking uses keyword matching.

    Later replace this function with:
        embeddings / vector search / RAG.

    IMPORTANT:
        Published cases and legacy validated cases can become Learning references.
    """

    keywords = _question_keywords(question)

    if not keywords:
        return []

    cases = await db.case_archive.find({
        "status": {"$in": ["published", "validated"]}
    }).sort(
        "created_at",
        -1
    ).to_list(
        length=200
    )

    ranked_cases = []

    for case in cases:

        searchable_text = " ".join([
            str(case.get("title", "")),
            str(case.get("description", "")),
            str(case.get("diagnosis", "")),
            str(case.get("explanation", "")),
            str(case.get("category", "")),
            str(case.get("custom_category", ""))
        ]).lower()

        score = 0

        matched_keywords = []

        for keyword in keywords:
            if keyword in searchable_text:
                score += 1
                matched_keywords.append(keyword)

        if score > 0:
            ranked_cases.append({
                "case": case,
                "score": score,
                "matched_keywords": matched_keywords
            })

    ranked_cases.sort(
        key=lambda item: item["score"],
        reverse=True
    )

    references = []

    for item in ranked_cases[:limit]:

        case = item["case"]

        references.append({
            "case_id": str(case["_id"]),
            "title": case.get(
                "title",
                "Untitled case"
            ),
            "diagnosis": case.get("diagnosis"),
            "description": case.get("description"),
            "explanation": case.get("explanation"),
            "matched_keywords": item[
                "matched_keywords"
            ],
            "relevance_score": item["score"]
        })

    return references


# ============================================================
# CHAT MODEL BOUNDARY
# ============================================================

async def generate_learning_response(
    *,
    user_message: str,
    conversation_history: list,
    retrieved_cases: list
):
    """
    TEMPORARY conversational-model implementation.

    Later replace the BODY of this function with your
    real LLM / chatbot API.

    The final model should receive:

        user question
        + previous conversation
        + validated Case Archive references

    Routes/frontend should not need to change.
    """

    # --------------------------------------------------------
    # Development response when relevant validated cases exist
    # --------------------------------------------------------

    if retrieved_cases:

        reference = retrieved_cases[0]

        diagnosis = reference.get(
            "diagnosis"
        )

        explanation = reference.get(
            "explanation"
        )

        title = reference.get(
            "title",
            "a validated case"
        )

        answer_parts = [
            f"You asked: \"{user_message}\"."
        ]

        if diagnosis:
            answer_parts.append(
                f"A relevant Case Archive entry discusses {diagnosis}."
            )

        if explanation:
            answer_parts.append(
                f"The case explanation notes: "
                f"{explanation}"
            )

        answer_parts.append(
            f"I found {len(retrieved_cases)} "
            f"relevant Case Archive reference(s), "
            f"including \"{title}\". "
            f"You can ask a follow-up question and "
            f"I'll continue using the available context."
        )

        return {
            "content": " ".join(answer_parts),
            "processing_mode": "dummy_chat_model",
            "used_case_references": True
        }

    # --------------------------------------------------------
    # No Case Archive reference
    # --------------------------------------------------------

    return {
        "content": (
            f"You asked: \"{user_message}\". "
            f"I couldn't find a sufficiently relevant "
            f"Case Archive entry for this question. "
            f"The current development chatbot does not yet use "
            f"the final medical language model, so its general "
            f"medical answer generation will be enabled when the "
            f"real chatbot model/API is integrated. "
            f"You can continue the conversation or ask another "
            f"laboratory-related question."
        ),
        "processing_mode": "dummy_chat_model",
        "used_case_references": False
    }


def generate_session_title(
    first_message: str
):
    """
    Temporary session-title generator.

    Later the LLM can generate better titles.
    """

    clean = first_message.strip()

    if len(clean) <= 60:
        return clean

    return clean[:57] + "..."
