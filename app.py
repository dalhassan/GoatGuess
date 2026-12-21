from flask import Flask, render_template, request, jsonify, url_for
from google.api_core.exceptions import AlreadyExists
from google.auth.exceptions import DefaultCredentialsError
from google.cloud import tasks_v2
from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter
from google.events.cloud import firestore as firestore_event_data
from google.protobuf.json_format import MessageToDict
from google.protobuf.message import DecodeError
import random
import string
from google import genai
from google.genai import types
import emoji
import json
import logging
import os
import re
import threading
import time
import traceback
from datetime import datetime, timezone
from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(
    level=getattr(
        logging,
        os.getenv("LOG_LEVEL", "INFO").upper(),
        logging.INFO
    ),
    format="%(levelname)s %(name)s %(message)s"
)
logger = logging.getLogger("goatguess")
app = Flask(__name__)

FIRESTORE_PROJECT_ID = os.getenv("GOOGLE_CLOUD_PROJECT", "goatguess-81fdf")
MAX_PLAYERS = 30
QUESTION_SECONDS = 15
CLOUD_TASKS_PROJECT = os.getenv("GOOGLE_CLOUD_PROJECT", FIRESTORE_PROJECT_ID)
CLOUD_TASKS_LOCATION = os.getenv("CLOUD_TASKS_LOCATION", "us-central1")
CLOUD_TASKS_QUEUE = os.getenv("CLOUD_TASKS_QUEUE", "gemini-generation")
USE_CLOUD_TASKS = os.getenv("USE_CLOUD_TASKS", "false").lower() == "true"
TASK_HANDLER_URL = os.getenv("QUESTION_TASK_URL")
CLOUD_TASKS_SERVICE_ACCOUNT_EMAIL = os.getenv(
    "CLOUD_TASKS_SERVICE_ACCOUNT_EMAIL",
    ""
)


def get_firebase_web_config():
    return {
        "apiKey": os.getenv("FIREBASE_API_KEY", ""),
        "authDomain": os.getenv(
            "FIREBASE_AUTH_DOMAIN",
            f"{FIRESTORE_PROJECT_ID}.firebaseapp.com"
        ),
        "projectId": FIRESTORE_PROJECT_ID
    }


genai_client = genai.Client(
    vertexai=True,
    project=FIRESTORE_PROJECT_ID,
    location="global"
)

def normalize_title(title):
    normalized = title.lower().strip()
    normalized = re.sub(r"[^a-z0-9]+", "-", normalized)
    return normalized.strip("-")


def normalize_player_name(name):
    return re.sub(r"\s+", " ", name.strip()).lower()


def is_valid_emoji_clue(value):
    if not isinstance(value, str):
        return False

    clue = value.strip()

    if not clue:
        return False

    compact_clue = re.sub(r"\s+", "", clue)
    emoji_matches = emoji.emoji_list(compact_clue)
    emoji_clusters = [match["emoji"] for match in emoji_matches]

    return "".join(emoji_clusters) == compact_clue and 2 <= len(emoji_clusters) <= 4


def get_recent_rounds(category, limit=5):
    query = (
        db.collection("round_history")
        .where(filter=FieldFilter("category", "==", category))
        .order_by("created_at", direction=firestore.Query.DESCENDING)
        .limit(limit)
    )

    rounds = []

    for doc in query.stream():
        data = doc.to_dict()
        titles = data.get("titles") or []
        normalized_titles = {
            normalize_title(title)
            for title in titles
            if normalize_title(title)
        }

        rounds.append({
            "titles": titles,
            "normalized_titles": normalized_titles
        })

    return rounds


def add_round_history_to_batch(batch, category, questions):
    titles = [
        question.get("correct_answer")
        for question in questions
        if question.get("correct_answer")
    ]

    history_ref = db.collection("round_history").document()
    batch.set(history_ref, {
        "category": category,
        "titles": titles,
        "created_at": firestore.SERVER_TIMESTAMP
    })


def shuffle_questions_and_options(questions):
    for question in questions:
        options = question.get("options", [])
        random.shuffle(options)

    random.shuffle(questions)

    if questions and questions[0].get("popularity") == "less_famous":
        approachable_indices = [
            index
            for index, question in enumerate(questions[1:], start=1)
            if question.get("popularity") in {
                "very_famous",
                "moderately_famous"
            }
        ]

        if approachable_indices:
            approachable_index = random.choice(approachable_indices)
            questions[0], questions[approachable_index] = (
                questions[approachable_index],
                questions[0]
            )

    for question in questions:
        question.pop("popularity", None)

    return questions


def is_transient_gemini_error(exc):
    error_text = str(exc)
    return any(code in error_text for code in ["429", "500", "503"])


def generate_content_with_retry(prompt, response_schema, max_attempts=3):
    last_error = None

    for attempt in range(1, max_attempts + 1):
        try:
            return genai_client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=response_schema
                )
            )
        except Exception as exc:
            last_error = exc

            if not is_transient_gemini_error(exc) or attempt == max_attempts:
                raise

            sleep_seconds = (0.6 * (2 ** (attempt - 1))) + random.uniform(0, 0.35)
            print(
                f"Transient Gemini error; retrying in {sleep_seconds:.2f}s",
                flush=True
            )
            time.sleep(sleep_seconds)

    raise last_error


def get_titles_from_rounds(rounds):
    titles = []
    seen_titles = set()

    for round_data in rounds:
        for title in round_data["titles"]:
            normalized_title = normalize_title(title)

            if normalized_title and normalized_title not in seen_titles:
                titles.append(title)
                seen_titles.add(normalized_title)

    return titles


def get_normalized_titles_from_rounds(rounds):
    normalized_titles = set()

    for round_data in rounds:
        normalized_titles.update(round_data["normalized_titles"])

    return normalized_titles


def get_popularity_targets(question_count):
    exact_targets = {
        5: {
            "very_famous": 1,
            "moderately_famous": 3,
            "less_famous": 1
        },
        10: {
            "very_famous": 2,
            "moderately_famous": 6,
            "less_famous": 2
        },
        15: {
            "very_famous": 3,
            "moderately_famous": 9,
            "less_famous": 3
        }
    }

    if question_count in exact_targets:
        return exact_targets[question_count].copy()

    very_famous = max(0, round(question_count * 0.2))
    less_famous = max(0, round(question_count * 0.2))
    moderately_famous = question_count - very_famous - less_famous

    return {
        "very_famous": very_famous,
        "moderately_famous": max(0, moderately_famous),
        "less_famous": less_famous
    }


def filter_diverse_questions(
    questions,
    blocked_titles,
    accepted_titles,
    accepted_clues,
    remaining_popularity_targets
):
    accepted_questions = []
    seen_titles = set(accepted_titles)
    seen_clues = set(accepted_clues)
    available_popularity = remaining_popularity_targets.copy()

    for question in questions:
        normalized_title = normalize_title(question.get("correct_answer", ""))
        normalized_clue = re.sub(r"\s+", "", question.get("emojis", ""))
        popularity = question.get("popularity")

        if not normalized_title or not normalized_clue:
            continue

        if (
            normalized_title in blocked_titles or
            normalized_title in seen_titles or
            normalized_clue in seen_clues
        ):
            continue

        if available_popularity.get(popularity, 0) <= 0:
            continue

        accepted_questions.append(question)
        seen_titles.add(normalized_title)
        seen_clues.add(normalized_clue)
        available_popularity[popularity] -= 1

    return accepted_questions


def generate_fresh_questions(category, question_count):
    target_count = int(question_count)
    popularity_targets = get_popularity_targets(target_count)
    recent_rounds = get_recent_rounds(category, limit=5)
    blocked_rounds = recent_rounds[:3]
    older_recent_rounds = recent_rounds[3:5]
    blocked_titles = get_normalized_titles_from_rounds(blocked_rounds)
    blocked_title_labels = get_titles_from_rounds(blocked_rounds)
    older_recent_titles = get_titles_from_rounds(older_recent_rounds)
    accepted_questions = []
    accepted_titles = set()
    accepted_clues = set()
    accepted_popularity = {
        popularity: 0
        for popularity in popularity_targets
    }
    max_attempts = 3

    for attempt in range(1, max_attempts + 1):
        remaining_count = target_count - len(accepted_questions)

        if remaining_count <= 0:
            break

        remaining_popularity_targets = {
            popularity: target - accepted_popularity[popularity]
            for popularity, target in popularity_targets.items()
        }

        print(
            f"Gemini diversity attempt {attempt}: "
            f"requesting {remaining_count} questions",
            flush=True
        )

        try:
            questions_data = generate_questions(
                category,
                remaining_count,
                blocked_title_labels,
                older_recent_titles,
                [
                    question["correct_answer"]
                    for question in accepted_questions
                ],
                remaining_popularity_targets
            )
        except ValueError as exc:
            print(
                f"Gemini returned an invalid batch; retrying: {exc}",
                flush=True
            )
            continue

        fresh_questions = filter_diverse_questions(
            questions_data["questions"],
            blocked_titles,
            accepted_titles,
            accepted_clues,
            remaining_popularity_targets
        )
        accepted_questions.extend(fresh_questions)
        accepted_titles.update(
            normalize_title(question["correct_answer"])
            for question in fresh_questions
        )
        accepted_clues.update(
            re.sub(r"\s+", "", question["emojis"])
            for question in fresh_questions
        )
        for question in fresh_questions:
            accepted_popularity[question["popularity"]] += 1
        print(
            f"Accepted {len(fresh_questions)} fresh questions; "
            f"{target_count - len(accepted_questions)} remaining",
            flush=True
        )

    if len(accepted_questions) == target_count:
        return {
            "questions": shuffle_questions_and_options(accepted_questions)
        }

    raise ValueError("Could not generate a sufficiently varied question round.")


def generate_questions(
    category,
    question_count,
    blocked_titles=None,
    older_recent_titles=None,
    accepted_round_titles=None,
    popularity_targets=None
):
    expected_count = int(question_count)
    blocked_titles = blocked_titles or []
    older_recent_titles = older_recent_titles or []
    accepted_round_titles = accepted_round_titles or []
    popularity_targets = popularity_targets or get_popularity_targets(expected_count)

    def format_title_list(titles):
        if not titles:
            return "- None"

        return "\n".join(f"- {title}" for title in titles)

    category_instructions = {
        "movies": (
            "Choose from a broad movie pool across classics, modern and recent "
            "movies, action, comedy, horror, thriller, sci-fi, fantasy, animation, "
            "family, drama, romance, and superhero films. Do not repeatedly rely "
            "only on the most globally famous titles, but keep every title "
            "recognizable to general-audience players."
        ),
        "tv": (
            "Choose from a broad TV pool across classics, modern and recent shows, "
            "drama, comedy, crime, fantasy, sci-fi, mystery, and thriller. "
            "Recognizable anime series are valid occasionally, but do not make every "
            "round contain anime or make the selection anime-heavy. Do not repeatedly "
            "rely only on the same handful of globally famous shows, but keep every "
            "title recognizable to general-audience players."
        ),
        "mixed": (
            "Create a varied mixture of movies and live-action TV across eras, genres, "
            "and popularity levels, with occasional recognizable anime when appropriate. "
            "Do not force a fixed movie/TV split and do not repeatedly rely only on the "
            "most globally famous titles, but keep every title recognizable to "
            "general-audience players."
        )
    }.get(category, "Use a broad selection across eras, genres, and popularity levels.")

    blocked_titles_text = format_title_list(blocked_titles)
    older_recent_titles_text = format_title_list(older_recent_titles)
    accepted_round_titles_text = format_title_list(accepted_round_titles)
    popularity_targets_text = "\n".join(
        f"- {popularity}: exactly {count}"
        for popularity, count in popularity_targets.items()
    )

    prompt = f"""
    Generate {question_count} quiz questions for a multiplayer game.

    Category: {category}

    Category diversity guidance:
    {category_instructions}

    RECENT BLOCKED TITLES (do not use):
    {blocked_titles_text}

    OLDER RECENT TITLES (prefer not to reuse, but allowed if necessary):
    {older_recent_titles_text}

    TITLES ALREADY ACCEPTED FOR THIS ROUND (do not use):
    {accepted_round_titles_text}

    POPULARITY TARGETS FOR THIS RESPONSE:
    {popularity_targets_text}

    General-audience popularity requirement:
    GoatGuess is for normal players, not hardcore movie/TV experts. Every correct
    answer and every distractor must be a title that a casual player is reasonably
    likely to recognize. Prioritize globally popular movies and TV shows,
    mainstream streaming hits, well-known franchises, popular classics, and recent
    widely discussed releases. Do not use niche, obscure, arthouse, cult, or
    country-specific titles just because they are critically acclaimed.
    Avoid options like Amelie, Dead Like Me, Miracle Workers, very obscure foreign
    films, or old shows most casual players would not know.

    Classify every question with one popularity value:
    - very_famous: extremely famous/easy-recognition titles, about 20% of a full round
    - moderately_famous: mainstream popular titles, about 60% of a full round
    - less_famous: slightly less obvious but still reasonably well-known titles,
      about 20% of a full round; never obscure

    Match the exact target counts above. The intended distribution is 20% very
    famous, 60% mainstream/popular, and 20% slightly harder but still recognizable
    titles. A partial refill may request a different exact combination.

    Difficulty must come from interpreting the emoji clue, not from knowing an
    obscure title. A hard question should use a recognizable title with more subtle
    or indirect emoji clues. Do not make a question difficult by choosing a movie
    or show that few people know.

    Create a fresh and varied set of titles. Use a broad selection across eras,
    genres, and popularity levels. Never repeat a correct_answer within this response.

    Every emoji clue must be distinctive to its specific correct answer, not merely
    descriptive of the title's general genre. Prefer iconic objects, recognizable
    settings, unique character roles, major story concepts, famous visual symbols,
    memorable scenes, important themes, famous character traits, technology,
    creatures, professions, and distinctive plot elements. Use 2-4 emojis per clue.
    Do not rely primarily on generic combinations such as hearts plus sadness,
    laughing/crying faces, thinking faces, fire plus swords, or rockets plus stars
    unless the complete clue uniquely identifies the answer among all four options.
    Mix clue patterns across the response; do not generate several questions with
    nearly identical emoji structures.

    Choose challenging but fair distractors. Never place titles from the same
    franchise or universe together when the clue could describe both. Apply this to
    sequels, prequels, spin-offs, and closely related titles generally, not only to
    obvious examples. Avoid distractors that are so similar to the correct answer
    that they become alternative defensible answers, but do not make them ridiculous
    or unrelated merely to make the question easy. Distractors must be recognizable
    titles and should have a plausible relationship to the correct answer or clue:
    same genre, similar premise, similar setting, similar era, similar themes, or a
    well-known title that could plausibly match part of the emojis. Do not make all
    distractors nearly identical.

    Before returning each question, mentally verify: Could these exact emoji clues
    reasonably describe any of the three incorrect options? If yes, replace the
    ambiguous emojis or the conflicting distractor. If the question still does not
    have exactly one defensible answer, discard it and generate a different question.
    Also verify that the emojis clearly fit the correct answer and are understandable
    to a normal player without an obscure interpretation. The player should think
    "Oh, of course" after seeing the result, not "that could have been either one."

    Final quality check before returning JSON:
    1. Is the correct title recognizable to a general audience?
    2. Are all three distractors also reasonably recognizable?
    3. Do the emojis specifically relate to the correct title?
    4. Could another option fit the emojis equally well?
    5. Is difficulty coming mainly from interpreting emojis, not obscurity?
    6. Are there exactly four unique options?
    7. Is there exactly one clearly best answer?
    8. Has this title already appeared in this response or accepted round titles?
    Regenerate any question that fails any check before returning the final JSON.

    Each question must contain:
    - emojis: ONLY standard Unicode emojis, 2-4 emojis.
      No words, letters, titles, explanations, punctuation, or text hints.
      Use real flag emojis for countries/nationalities, such as:
      🇬🇧 🇺🇸 🇯🇵 🇰🇷 🇫🇷 🇮🇹 🇪🇸 🇸🇦
      Do not write "UK", "British", "USA", or country names.
      The clue should be understandable but must not directly reveal the answer.
      Good examples: 🧊🚢💔, 🕷️🧑🏙️, 🇬🇧👑🏰, 🦁👑🌅
      Bad examples: Titanic 🧊🚢, British 👑, UK 🇬🇧, spider man 🕷️
    - exactly 4 answer options, all unique
    - exactly one correct answer whose text exactly matches one option
    - difficulty
    - type: movie or tv
    - popularity: very_famous, moderately_famous, or less_famous

    Return ONLY valid JSON.

    Format:

    {{
      "questions": [
        {{
          "emojis": "🧊 🚢 💔",
          "options": [
            "Avatar",
            "Titanic",
            "Interstellar",
            "The Notebook"
          ],
          "correct_answer": "Titanic",
          "difficulty": "easy",
          "type": "movie",
          "popularity": "very_famous"
        }}
      ]
    }}
    """

    response_schema = types.Schema(
        type=types.Type.OBJECT,
        required=["questions"],
        properties={
            "questions": types.Schema(
                type=types.Type.ARRAY,
                items=types.Schema(
                    type=types.Type.OBJECT,
                    required=[
                        "emojis",
                        "options",
                        "correct_answer",
                        "difficulty",
                        "type",
                        "popularity"
                    ],
                    properties={
                        "emojis": types.Schema(type=types.Type.STRING),
                        "options": types.Schema(
                            type=types.Type.ARRAY,
                            min_items=4,
                            max_items=4,
                            items=types.Schema(type=types.Type.STRING)
                        ),
                        "correct_answer": types.Schema(type=types.Type.STRING),
                        "difficulty": types.Schema(type=types.Type.STRING),
                        "type": types.Schema(type=types.Type.STRING),
                        "popularity": types.Schema(type=types.Type.STRING)
                    }
                )
            )
        }
    )

    response = generate_content_with_retry(prompt, response_schema)

    print(
        f"Gemini response received: {len(response.text or '')} characters",
        flush=True
    )

    if not response.text or not response.text.strip():
        raise ValueError("Gemini returned an empty response.")

    questions_data = json.loads(response.text)
    questions = questions_data.get("questions")

    if not isinstance(questions, list):
        raise ValueError("Gemini response does not contain a questions list.")

    if len(questions) != expected_count:
        raise ValueError(
            f"Gemini returned {len(questions)} questions, expected {expected_count}."
        )

    observed_popularity = {
        popularity: 0
        for popularity in popularity_targets
    }

    for index, question in enumerate(questions, start=1):
        options = question.get("options")
        correct_answer = question.get("correct_answer")
        emojis = question.get("emojis")
        popularity = question.get("popularity")

        if not is_valid_emoji_clue(emojis):
            print(
                "Rejected emoji clue:",
                repr(question.get("emojis")),
                flush=True
            )
            raise ValueError(f"Question {index} has an invalid emoji-only clue.")

        if not isinstance(options, list) or len(options) != 4:
            raise ValueError(f"Question {index} does not have exactly 4 options.")

        normalized_options = [normalize_title(option) for option in options]

        if any(not option for option in normalized_options):
            raise ValueError(f"Question {index} contains an empty answer option.")

        if len(set(normalized_options)) != 4:
            raise ValueError(f"Question {index} does not have 4 unique options.")

        if options.count(correct_answer) != 1:
            raise ValueError(
                f"Question {index} correct_answer must exactly match one option."
            )

        if popularity not in popularity_targets:
            raise ValueError(f"Question {index} has an invalid popularity level.")

        observed_popularity[popularity] += 1

    if observed_popularity != popularity_targets:
        raise ValueError(
            "Gemini returned popularity counts "
            f"{observed_popularity}, expected {popularity_targets}."
        )

    return questions_data

def create_firestore_client():
    try:
        return firestore.Client(project=FIRESTORE_PROJECT_ID)
    except DefaultCredentialsError:
        print(
            "Firestore authentication is missing. Run this locally:\n"
            "gcloud auth application-default login"
        )
        raise


# Connect to Firestore using Application Default Credentials.
db = create_firestore_client()


def get_safe_generation_error(exc):
    message = str(exc).strip() or exc.__class__.__name__
    message = re.sub(r"\s+", " ", message)
    return message[:240]


def get_task_handler_url():
    if TASK_HANDLER_URL:
        return TASK_HANDLER_URL

    return url_for("generate_questions_task", _external=True)


def build_generation_task_name(game_id):
    return f"generate-questions-{game_id}"


def enqueue_question_generation_task(game_id):
    task_name = build_generation_task_name(game_id)

    if not USE_CLOUD_TASKS:
        thread = threading.Thread(
            target=run_local_question_generation,
            args=(game_id,),
            daemon=True
        )
        thread.start()
        return f"local-background:{task_name}"

    client = tasks_v2.CloudTasksClient()
    parent = client.queue_path(
        CLOUD_TASKS_PROJECT,
        CLOUD_TASKS_LOCATION,
        CLOUD_TASKS_QUEUE
    )
    full_task_name = client.task_path(
        CLOUD_TASKS_PROJECT,
        CLOUD_TASKS_LOCATION,
        CLOUD_TASKS_QUEUE,
        task_name
    )
    task = {
        "name": full_task_name,
        "http_request": {
            "http_method": tasks_v2.HttpMethod.POST,
            "url": get_task_handler_url(),
            "headers": {
                "Content-Type": "application/json"
            },
            "body": json.dumps({
                "game_id": game_id
            }).encode("utf-8")
        }
    }

    if CLOUD_TASKS_SERVICE_ACCOUNT_EMAIL:
        task["http_request"]["oidc_token"] = {
            "service_account_email": CLOUD_TASKS_SERVICE_ACCOUNT_EMAIL
        }

    try:
        created_task = client.create_task(
            request={
                "parent": parent,
                "task": task
            }
        )
        return created_task.name
    except AlreadyExists:
        print(
            f"Question generation task already exists for game {game_id}",
            flush=True
        )
        return full_task_name


def run_local_question_generation(game_id):
    with app.app_context():
        try:
            generate_questions_for_game(game_id)
        except Exception as exc:
            print(
                f"Local question generation failed for {game_id}: {exc}",
                flush=True
            )
            traceback.print_exc()


def is_authorized_task_request():
    if not USE_CLOUD_TASKS:
        return True

    return bool(request.headers.get("X-CloudTasks-QueueName"))


def generate_questions_for_game(game_id):
    game_ref = db.collection("games").document(game_id)
    game_doc = game_ref.get()

    if not game_doc.exists:
        print(f"Question generation skipped: game {game_id} not found", flush=True)
        return {
            "success": True,
            "skipped": "missing_game"
        }

    game_data = game_doc.to_dict()

    if game_data.get("questions_ready") is True:
        print(f"Question generation skipped: game {game_id} already ready", flush=True)
        return {
            "success": True,
            "skipped": "already_ready"
        }

    game_ref.update({
        "question_generation_status": "generating",
        "question_generation_error": None,
        "question_generation_started_at": firestore.SERVER_TIMESTAMP
    })

    try:
        print(f"Calling Gemini for game {game_id}", flush=True)
        questions_data = generate_fresh_questions(
            game_data["category"],
            game_data["question_count"]
        )
        questions = questions_data["questions"]
        print(f"Number of questions generated: {len(questions)}", flush=True)

        fresh_game_doc = game_ref.get()
        if fresh_game_doc.exists:
            fresh_game_data = fresh_game_doc.to_dict()
            if fresh_game_data.get("questions_ready") is True:
                print(
                    f"Question generation result ignored: game {game_id} already ready",
                    flush=True
                )
                return {
                    "success": True,
                    "skipped": "already_ready_after_generation"
                }

        batch = db.batch()
        batch.update(game_ref, {
            "questions": questions,
            "questions_ready": True,
            "question_generation_status": "ready",
            "question_generation_error": None,
            "question_generation_finished_at": firestore.SERVER_TIMESTAMP
        })
        add_round_history_to_batch(batch, game_data["category"], questions)
        batch.commit()

        logger.info("QUESTIONS_READY game_id=%s", game_id)
        return {
            "success": True
        }
    except Exception as exc:
        safe_error = get_safe_generation_error(exc)
        logger.exception(
            "QUESTION_GENERATION_FAILED game_id=%s error_type=%s",
            game_id,
            type(exc).__name__
        )
        game_ref.update({
            "questions_ready": False,
            "question_generation_status": "failed",
            "question_generation_error": safe_error,
            "question_generation_finished_at": firestore.SERVER_TIMESTAMP
        })
        raise


@firestore.transactional
def start_game_transaction(transaction, game_ref, player_id):
    game_snapshot = game_ref.get(transaction=transaction)

    if not game_snapshot.exists:
        return {
            "success": False,
            "error": "Game not found",
            "status_code": 404
        }

    game_data = game_snapshot.to_dict()
    game_status = game_data.get("status")

    if player_id != game_data.get("host_player_id"):
        return {
            "success": False,
            "error": "Only the host can start the game",
            "status_code": 403
        }

    if game_status in ["playing", "finished"]:
        return {
            "success": False,
            "error": "Game has already started",
            "status_code": 400
        }

    if game_status != "waiting":
        return {
            "success": False,
            "error": "Game is not ready to start",
            "status_code": 400
        }

    if game_data.get("questions_ready") is not True:
        return {
            "success": False,
            "error": "Questions are still being prepared",
            "status_code": 400
        }

    if not game_data.get("questions"):
        return {
            "success": False,
            "error": "Questions are still being prepared",
            "status_code": 400
        }

    transaction.update(game_ref, {
        "status": "playing",
        "current_question_index": 0,
        "question_started_at": firestore.SERVER_TIMESTAMP
    })

    return {
        "success": True
    }


def generate_game_id():
    characters = string.ascii_uppercase + string.digits
    return "".join(random.choices(characters, k=6))


def build_leaderboard(players):
    ranked_players = sorted(
        players,
        key=lambda player: (
            -player.get("score", 0),
            player.get("total_response_time_ms", 0),
            player.get("name", ""),
            player.get("player_id", "")
        )
    )

    leaderboard = []

    for index, player in enumerate(ranked_players[:3], start=1):
        leaderboard.append({
            "player_id": player["player_id"],
            "name": player.get("name"),
            "score": player.get("score", 0),
            "progress": player.get("progress", 0),
            "total_response_time_ms": player.get("total_response_time_ms", 0),
            "rank": index
        })

    return leaderboard


def utc_now():
    return datetime.now(timezone.utc)


def timestamp_to_utc(value):
    if value is None:
        return None

    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)

    return value.astimezone(timezone.utc)


def question_elapsed_seconds(question_started_at):
    started_at = timestamp_to_utc(question_started_at)

    if not started_at:
        return 0

    return (utc_now() - started_at).total_seconds()


def is_question_expired(question_started_at):
    return question_elapsed_seconds(question_started_at) >= QUESTION_SECONDS


@firestore.transactional
def join_game_transaction(
    transaction,
    game_ref,
    player_ref,
    name_ref,
    player_name,
    normalized_name
):
    game_snapshot = game_ref.get(transaction=transaction)

    if not game_snapshot.exists:
        return {
            "success": False,
            "error": "Game not found",
            "status_code": 404
        }

    game_data = game_snapshot.to_dict()

    if game_data.get("status") != "waiting":
        return {
            "success": False,
            "error": "Game has already started",
            "status_code": 409
        }

    name_snapshot = name_ref.get(transaction=transaction)

    if name_snapshot.exists:
        return {
            "success": False,
            "error": "This name is already taken",
            "status_code": 400
        }

    player_count = game_data.get("player_count")
    existing_player_count = 0
    players_query = game_ref.collection("players").stream(
        transaction=transaction
    )

    for player_doc in players_query:
        existing_player_count += 1
        player_data = player_doc.to_dict()

        if normalize_player_name(player_data.get("name") or "") == normalized_name:
            return {
                "success": False,
                "error": "This name is already taken",
                "status_code": 400
            }

    if player_count is None:
        player_count = existing_player_count
    else:
        player_count = max(player_count, existing_player_count)

    if player_count >= MAX_PLAYERS:
        return {
            "success": False,
            "error": "This game is full (30/30 players)",
            "status_code": 400
        }

    transaction.set(player_ref, {
        "name": player_name,
        "score": 0,
        "progress": 0,
        "finished": False,
        "answered_question_index": None,
        "total_response_time_ms": 0,
        "joined_at": firestore.SERVER_TIMESTAMP
    })
    transaction.set(name_ref, {
        "name": player_name,
        "normalized_name": normalized_name,
        "player_id": player_ref.id,
        "created_at": firestore.SERVER_TIMESTAMP
    })
    transaction.update(game_ref, {
        "player_count": player_count + 1
    })

    return {
        "success": True,
        "player_id": player_ref.id
    }


@firestore.transactional
def create_rematch_transaction(
    transaction,
    old_game_ref,
    old_player_ref,
    new_game_ref,
    new_host_ref,
    player_id
):
    old_game_snapshot = old_game_ref.get(transaction=transaction)
    old_player_snapshot = old_player_ref.get(transaction=transaction)

    if not old_game_snapshot.exists:
        return {
            "success": False,
            "error": "Game not found",
            "status_code": 404
        }

    if not old_player_snapshot.exists:
        return {
            "success": False,
            "error": "Player not found",
            "status_code": 404
        }

    old_game_data = old_game_snapshot.to_dict()
    old_player_data = old_player_snapshot.to_dict()

    if old_game_data.get("status") != "finished":
        return {
            "success": False,
            "error": "Game is not finished",
            "status_code": 400
        }

    if player_id != old_game_data.get("host_player_id"):
        return {
            "success": False,
            "error": "Only the host can create the rematch",
            "status_code": 403
        }

    existing_rematch_id = old_game_data.get("rematch_game_id")

    if existing_rematch_id:
        existing_rematch_ref = db.collection("games").document(
            existing_rematch_id
        )
        existing_rematch_snapshot = existing_rematch_ref.get(
            transaction=transaction
        )
        existing_rematch_data = (
            existing_rematch_snapshot.to_dict()
            if existing_rematch_snapshot.exists
            else {}
        )
        existing_host_player_id = (
            old_game_data.get("rematch_host_player_id")
            or existing_rematch_data.get("host_player_id")
        )

        return {
            "success": True,
            "created": False,
            "game_id": existing_rematch_id,
            "player_id": existing_host_player_id
        }

    new_game_snapshot = new_game_ref.get(transaction=transaction)

    if new_game_snapshot.exists:
        return {
            "success": False,
            "error": "Could not allocate a rematch game ID",
            "status_code": 409
        }

    host_name = (old_player_data.get("name") or "").strip()

    if not host_name:
        return {
            "success": False,
            "error": "Player name not found",
            "status_code": 400
        }

    normalized_host_name = normalize_player_name(host_name)
    new_name_ref = new_game_ref.collection("player_names").document(
        normalized_host_name
    )
    transaction.set(new_game_ref, {
        "game_id": new_game_ref.id,
        "category": old_game_data.get("category"),
        "question_count": old_game_data.get("question_count"),
        "host_player_id": new_host_ref.id,
        "player_count": 1,
        "status": "waiting",
        "questions_ready": False,
        "question_generation_status": "queued",
        "question_generation_error": None,
        "current_question_index": None,
        "question_started_at": None,
        "winner": None,
        "finished_at": None,
        "leaderboard": [],
        "created_at": firestore.SERVER_TIMESTAMP
    })
    transaction.set(new_host_ref, {
        "name": host_name,
        "score": 0,
        "progress": 0,
        "finished": False,
        "answered_question_index": None,
        "total_response_time_ms": 0,
        "joined_at": firestore.SERVER_TIMESTAMP
    })
    transaction.set(new_name_ref, {
        "name": host_name,
        "normalized_name": normalized_host_name,
        "player_id": new_host_ref.id,
        "created_at": firestore.SERVER_TIMESTAMP
    })
    transaction.update(old_game_ref, {
        "rematch_game_id": new_game_ref.id,
        "rematch_host_player_id": new_host_ref.id,
        "rematch_created_at": firestore.SERVER_TIMESTAMP
    })
    transaction.update(old_player_ref, {
        "rematch_game_id": new_game_ref.id,
        "rematch_player_id": new_host_ref.id
    })

    return {
        "success": True,
        "created": True,
        "game_id": new_game_ref.id,
        "player_id": new_host_ref.id
    }


@firestore.transactional
def join_rematch_transaction(
    transaction,
    old_game_ref,
    old_player_ref,
    new_player_id
):
    old_game_snapshot = old_game_ref.get(transaction=transaction)
    old_player_snapshot = old_player_ref.get(transaction=transaction)

    if not old_game_snapshot.exists:
        return {
            "success": False,
            "error": "Game not found",
            "status_code": 404
        }

    if not old_player_snapshot.exists:
        return {
            "success": False,
            "error": "Player not found",
            "status_code": 404
        }

    old_game_data = old_game_snapshot.to_dict()
    old_player_data = old_player_snapshot.to_dict()

    if old_game_data.get("status") != "finished":
        return {
            "success": False,
            "error": "Game is not finished",
            "status_code": 400
        }

    rematch_game_id = old_game_data.get("rematch_game_id")

    if not rematch_game_id:
        return {
            "success": True,
            "waiting": True
        }

    existing_player_id = old_player_data.get("rematch_player_id")

    if (
        old_player_data.get("rematch_game_id") == rematch_game_id
        and existing_player_id
    ):
        return {
            "success": True,
            "waiting": False,
            "game_id": rematch_game_id,
            "player_id": existing_player_id
        }

    rematch_game_ref = db.collection("games").document(rematch_game_id)
    rematch_game_snapshot = rematch_game_ref.get(transaction=transaction)

    if not rematch_game_snapshot.exists:
        return {
            "success": False,
            "error": "Rematch game not found",
            "status_code": 404
        }

    rematch_game_data = rematch_game_snapshot.to_dict()

    if rematch_game_data.get("status") != "waiting":
        return {
            "success": False,
            "error": "The rematch is no longer accepting players",
            "status_code": 400
        }

    player_name = (old_player_data.get("name") or "").strip()

    if not player_name:
        return {
            "success": False,
            "error": "Player name not found",
            "status_code": 400
        }

    normalized_name = normalize_player_name(player_name)
    name_ref = rematch_game_ref.collection("player_names").document(
        normalized_name
    )
    name_snapshot = name_ref.get(transaction=transaction)

    if name_snapshot.exists:
        existing_name_player_id = name_snapshot.to_dict().get("player_id")
        transaction.update(old_player_ref, {
            "rematch_game_id": rematch_game_id,
            "rematch_player_id": existing_name_player_id
        })
        return {
            "success": True,
            "waiting": False,
            "game_id": rematch_game_id,
            "player_id": existing_name_player_id
        }

    player_count = rematch_game_data.get("player_count", 0)

    if player_count >= MAX_PLAYERS:
        return {
            "success": False,
            "error": "This game is full (30/30 players)",
            "status_code": 400
        }

    new_player_ref = rematch_game_ref.collection("players").document(
        new_player_id
    )
    transaction.set(new_player_ref, {
        "name": player_name,
        "score": 0,
        "progress": 0,
        "finished": False,
        "answered_question_index": None,
        "total_response_time_ms": 0,
        "joined_at": firestore.SERVER_TIMESTAMP
    })
    transaction.set(name_ref, {
        "name": player_name,
        "normalized_name": normalized_name,
        "player_id": new_player_ref.id,
        "created_at": firestore.SERVER_TIMESTAMP
    })
    transaction.update(rematch_game_ref, {
        "player_count": player_count + 1
    })
    transaction.update(old_player_ref, {
        "rematch_game_id": rematch_game_id,
        "rematch_player_id": new_player_ref.id
    })

    return {
        "success": True,
        "waiting": False,
        "game_id": rematch_game_id,
        "player_id": new_player_ref.id
    }


@firestore.transactional
def process_answer_transaction(
    transaction,
    game_ref,
    player_ref,
    question_index,
    selected_answer,
    player_id
):
    game_snapshot = game_ref.get(transaction=transaction)

    if not game_snapshot.exists:
        return {
            "success": False,
            "error": "Game not found",
            "status_code": 404
        }

    game_data = game_snapshot.to_dict()

    if game_data.get("status") != "playing":
        error_message = "Game has finished"
        if game_data.get("status") != "finished":
            error_message = "Game is not accepting answers"

        return {
            "success": False,
            "error": error_message,
            "status_code": 400
        }

    questions = game_data.get("questions") or []
    total_questions = len(questions)
    current_question_index = game_data.get("current_question_index", 0)
    question_started_at = game_data.get("question_started_at")

    if question_index < 0 or question_index >= total_questions:
        return {
            "success": False,
            "error": "Invalid question index",
            "status_code": 400
        }

    if question_index != current_question_index:
        return {
            "success": False,
            "error": "This question is no longer active",
            "status_code": 400
        }

    if is_question_expired(question_started_at):
        return {
            "success": False,
            "error": "Question time has expired",
            "status_code": 400
        }

    player_snapshot = player_ref.get(transaction=transaction)

    if not player_snapshot.exists:
        return {
            "success": False,
            "error": "Player not found",
            "status_code": 404
        }

    question = questions[question_index]
    correct_answer = question.get("correct_answer")
    is_correct = selected_answer == correct_answer

    player_data = player_snapshot.to_dict()

    if player_data.get("answered_question_index") == question_index:
        return {
            "success": False,
            "error": "You already answered this question",
            "status_code": 400
        }

    current_score = player_data.get("score", 0)
    new_score = current_score + 1 if is_correct else current_score
    new_progress = question_index + 1
    current_total_response_time = player_data.get("total_response_time_ms", 0)
    response_time_ms = max(
        0,
        int(question_elapsed_seconds(question_started_at) * 1000)
    )
    new_total_response_time = current_total_response_time

    if is_correct:
        new_total_response_time += response_time_ms

    player_update = {
        "score": new_score,
        "progress": max(player_data.get("progress", 0), new_progress),
        "answered_question_index": question_index,
        "last_answer_correct": is_correct,
        "last_answered_at": firestore.SERVER_TIMESTAMP,
        "last_response_time_ms": response_time_ms,
        "total_response_time_ms": new_total_response_time
    }

    transaction.update(player_ref, player_update)

    return {
        "success": True,
        "correct": is_correct,
        "score": new_score,
        "progress": max(player_data.get("progress", 0), new_progress),
        "response_time_ms": response_time_ms
    }


@firestore.transactional
def advance_question_transaction(transaction, game_ref, expected_question_index):
    game_snapshot = game_ref.get(transaction=transaction)

    if not game_snapshot.exists:
        return {
            "success": False,
            "error": "Game not found",
            "status_code": 404
        }

    game_data = game_snapshot.to_dict()

    if game_data.get("status") != "playing":
        return {
            "success": True,
            "advanced": False,
            "status": game_data.get("status"),
            "current_question_index": game_data.get("current_question_index")
        }

    current_question_index = game_data.get("current_question_index", 0)

    if expected_question_index != current_question_index:
        return {
            "success": True,
            "advanced": False,
            "status": game_data.get("status"),
            "current_question_index": current_question_index
        }

    if not is_question_expired(game_data.get("question_started_at")):
        return {
            "success": False,
            "error": "Question timer has not expired",
            "status_code": 400
        }

    questions = game_data.get("questions") or []
    total_questions = len(questions)

    if total_questions == 0:
        return {
            "success": False,
            "error": "No questions found",
            "status_code": 400
        }

    completed_progress = current_question_index + 1
    is_final_question = completed_progress >= total_questions
    players = []
    players_query = game_ref.collection("players").stream(
        transaction=transaction
    )

    for player_doc in players_query:
        player_data = player_doc.to_dict()
        player_progress = max(
            player_data.get("progress", 0),
            completed_progress
        )

        player_update = {
            "progress": player_progress
        }

        if is_final_question:
            player_update.update({
                "finished": True,
                "finished_at": firestore.SERVER_TIMESTAMP
            })

        transaction.update(player_doc.reference, player_update)

        players.append({
            "player_id": player_doc.id,
            "name": player_data.get("name"),
            "score": player_data.get("score", 0),
            "progress": player_progress,
            "total_response_time_ms": player_data.get(
                "total_response_time_ms",
                0
            )
        })

    if is_final_question:
        leaderboard = build_leaderboard(players)
        winner_id = leaderboard[0]["player_id"] if leaderboard else None
        transaction.update(game_ref, {
            "status": "finished",
            "winner": winner_id,
            "finished_at": firestore.SERVER_TIMESTAMP,
            "leaderboard": leaderboard
        })

        return {
            "success": True,
            "advanced": True,
            "status": "finished",
            "current_question_index": current_question_index,
            "winner": winner_id
        }

    next_question_index = current_question_index + 1
    transaction.update(game_ref, {
        "current_question_index": next_question_index,
        "question_started_at": firestore.SERVER_TIMESTAMP
    })

    return {
        "success": True,
        "advanced": True,
        "status": "playing",
        "current_question_index": next_question_index
    }


@app.route("/")
def home():
    return render_template("index.html")


@app.route("/create")
def create_page():
    return render_template("create.html")


@app.route("/game/<game_id>")
def game_lobby(game_id):
    game_ref = db.collection("games").document(game_id)
    game_doc = game_ref.get()

    if not game_doc.exists:
        return "Game not found", 404

    players = []

    for player_doc in game_ref.collection("players").stream():
        player_data = player_doc.to_dict()
        player_data["id"] = player_doc.id
        players.append(player_data)

    game_data = game_doc.to_dict()

    return render_template(
        "lobby.html",
        game=game_data,
        game_id=game_id,
        share_link=url_for("shared_join_page", game_id=game_id, _external=True),
        players=players,
        player_count=game_data.get("player_count", len(players)),
        max_players=MAX_PLAYERS,
        page_data={
            "firebaseConfig": get_firebase_web_config(),
            "lobby": {
                "gameId": game_id,
                "hostPlayerId": game_data.get("host_player_id")
            }
        }
    )


@app.route("/api/games", methods=["POST"])
def create_game():

    data = request.get_json()

    host_name = (data.get("host_name") or "").strip()
    category = data.get("category")
    question_count = data.get("question_count")

    if not host_name:
        return jsonify({
            "success": False,
            "error": "Host name is required"
        }), 400

    game_id = generate_game_id()
    game_ref = db.collection("games").document(game_id)
    host_player_ref = game_ref.collection("players").document()
    normalized_host_name = normalize_player_name(host_name)
    host_name_ref = game_ref.collection("player_names").document(
        normalized_host_name
    )

    game = {
        "game_id": game_id,
        "category": category,
        "question_count": question_count,
        "host_player_id": host_player_ref.id,
        "player_count": 1,
        "status": "waiting",
        "questions_ready": False,
        "question_generation_status": "queued",
        "question_generation_error": None,
        "current_question_index": None,
        "question_started_at": None,
        "winner": None,
        "finished_at": None,
        "leaderboard": [],
        "created_at": firestore.SERVER_TIMESTAMP
    }

    batch = db.batch()
    batch.set(game_ref, game)
    batch.set(host_player_ref, {
        "name": host_name,
        "score": 0,
        "progress": 0,
        "finished": False,
        "answered_question_index": None,
        "total_response_time_ms": 0,
        "joined_at": firestore.SERVER_TIMESTAMP
    })
    batch.set(host_name_ref, {
        "name": host_name,
        "normalized_name": normalized_host_name,
        "player_id": host_player_ref.id,
        "created_at": firestore.SERVER_TIMESTAMP
    })
    batch.commit()

    logger.info(
        "GAME_CREATED game_id=%s category=%s question_count=%s",
        game_id,
        category,
        question_count
    )

    try:
        task_name = enqueue_question_generation_task(game_id)
        game_ref.update({
            "generation_task_name": task_name,
            "question_generation_enqueued_at": firestore.SERVER_TIMESTAMP
        })
    except Exception as exc:
        print(f"Could not enqueue question generation task: {exc}", flush=True)
        traceback.print_exc()
        game_ref.update({
            "questions_ready": False,
            "question_generation_status": "failed",
            "question_generation_error": get_safe_generation_error(exc)
        })

    return jsonify({
        "success": True,
        "game_id": game_id,
        "host_player_id": host_player_ref.id
    })


@app.route("/tasks/generate-questions", methods=["POST"])
def generate_questions_task():
    if not is_authorized_task_request():
        return jsonify({
            "success": False,
            "error": "Unauthorized task request"
        }), 403

    data = request.get_json(silent=True) or {}
    game_id = data.get("game_id")

    if not game_id:
        return jsonify({
            "success": False,
            "error": "game_id is required"
        }), 400

    try:
        result = generate_questions_for_game(game_id)
        return jsonify(result)
    except Exception as exc:
        return jsonify({
            "success": False,
            "error": get_safe_generation_error(exc)
        }), 500


@app.route("/join")
def join_page():
    return render_template("join.html", game_id=None)


@app.route("/game/<game_id>/join")
def shared_join_page(game_id):
    game_ref = db.collection("games").document(game_id)
    game_doc = game_ref.get()

    if not game_doc.exists:
        return "Game not found", 404

    game_data = game_doc.to_dict()

    if game_data.get("status") != "waiting":
        return "This game is no longer accepting players", 400

    return render_template("join.html", game_id=game_id)

@app.route("/api/games/<game_id>/join", methods=["POST"])
def join_game(game_id):

    data = request.get_json()

    player_name = (data.get("name") or "").strip()

    if not player_name:
        return jsonify({
            "success": False,
            "error": "Name is required"
        }), 400

    normalized_name = normalize_player_name(player_name)
    game_ref = db.collection("games").document(game_id)
    player_ref = game_ref.collection("players").document()
    name_ref = game_ref.collection("player_names").document(normalized_name)
    transaction = db.transaction()
    result = join_game_transaction(
        transaction,
        game_ref,
        player_ref,
        name_ref,
        player_name,
        normalized_name
    )

    if not result["success"]:
        return jsonify({
            "success": False,
            "error": result["error"]
        }), result["status_code"]

    return jsonify({
        "success": True,
        "player_id": result["player_id"]
    })

@app.route("/api/games/<game_id>/players", methods=["GET"])
def get_players(game_id):

    game_ref = db.collection("games").document(game_id)

    if not game_ref.get().exists:
        return jsonify({
            "success": False,
            "error": "Game not found"
        }), 404

    players_ref = game_ref.collection("players").stream()

    players = []

    for player in players_ref:
        player_data = player.to_dict()

        players.append({
            "id": player.id,
            "name": player_data.get("name")
        })

    return jsonify({
        "success": True,
        "players": players,
        "max_players": MAX_PLAYERS
    })

@app.route("/api/games/<game_id>/status", methods=["GET"])
def get_game_status(game_id):
    game_ref = db.collection("games").document(game_id)
    game_doc = game_ref.get()

    if not game_doc.exists:
        return jsonify({
            "success": False,
            "error": "Game not found"
        }), 404

    game_data = game_doc.to_dict()

    return jsonify({
        "success": True,
        "status": game_data.get("status"),
        "winner": game_data.get("winner"),
        "host_player_id": game_data.get("host_player_id"),
        "player_count": game_data.get("player_count"),
        "max_players": MAX_PLAYERS
    })

@app.route("/api/games/<game_id>/players/<player_id>/answer", methods=["POST"])
def submit_answer(game_id, player_id):
    data = request.get_json() or {}
    question_index = data.get("question_index")
    selected_answer = data.get("selected_answer")

    print("Player answer received", flush=True)
    print(f"Game ID: {game_id}", flush=True)
    print(f"Player ID: {player_id}", flush=True)
    print(f"Question index: {question_index}", flush=True)

    if not isinstance(question_index, int):
        return jsonify({
            "success": False,
            "error": "question_index is required"
        }), 400

    if selected_answer is None:
        return jsonify({
            "success": False,
            "error": "selected_answer is required"
        }), 400

    game_ref = db.collection("games").document(game_id)
    player_ref = game_ref.collection("players").document(player_id)
    transaction = db.transaction()
    result = process_answer_transaction(
        transaction,
        game_ref,
        player_ref,
        question_index,
        selected_answer,
        player_id
    )

    if not result["success"]:
        return jsonify({
            "success": False,
            "error": result["error"]
        }), result["status_code"]

    print("Correct" if result["correct"] else "Incorrect", flush=True)
    print(f"New score: {result['score']}", flush=True)
    print(f"New progress: {result['progress']}", flush=True)

    return jsonify(result)


@app.route("/api/games/<game_id>/advance", methods=["POST"])
def advance_question(game_id):
    data = request.get_json(silent=True) or {}
    question_index = data.get("question_index")

    if not isinstance(question_index, int):
        return jsonify({
            "success": False,
            "error": "question_index is required"
        }), 400

    print("Advance request received", flush=True)
    print(f"Game ID: {game_id}", flush=True)
    print(f"Question index: {question_index}", flush=True)

    game_ref = db.collection("games").document(game_id)
    transaction = db.transaction()
    result = advance_question_transaction(
        transaction,
        game_ref,
        question_index
    )

    if not result["success"]:
        return jsonify({
            "success": False,
            "error": result["error"]
        }), result["status_code"]

    if result.get("status") == "finished" and result.get("advanced"):
        logger.info("GAME_FINISHED game_id=%s", game_id)

    print(
        f"Advance result: {result.get('status')} "
        f"index={result.get('current_question_index')}",
        flush=True
    )

    return jsonify(result)


@app.route("/api/games/<game_id>/start", methods=["POST"])
def start_game(game_id):
    print("Start request received", flush=True)
    print(f"Game ID: {game_id}", flush=True)
    data = request.get_json(silent=True) or {}
    player_id = data.get("player_id")

    game_ref = db.collection("games").document(game_id)
    transaction = db.transaction()
    result = start_game_transaction(transaction, game_ref, player_id)

    if not result["success"]:
        print(f"Start request blocked: {result['error']}", flush=True)
        return jsonify({
            "success": False,
            "error": result["error"]
        }), result["status_code"]

    logger.info("GAME_STARTED game_id=%s", game_id)
    return jsonify({
        "success": True
    })

@app.route("/game/<game_id>/quiz")
def quiz_page(game_id):
    game_ref = db.collection("games").document(game_id)
    game_doc = game_ref.get()

    if not game_doc.exists:
        return "Game not found", 404

    game_data = game_doc.to_dict()

    if game_data.get("status") != "playing":
        return "Game is not playing", 400

    questions = game_data.get("questions")

    if not questions:
        return "No questions found", 400

    return render_template(
        "quiz.html",
        game_id=game_id,
        page_data={
            "firebaseConfig": get_firebase_web_config(),
            "quiz": {
                "questions": questions,
                "gameId": game_id,
                "questionSeconds": QUESTION_SECONDS
            }
        }
    )

@app.route("/game/<game_id>/results")
def results_page(game_id):
    game_ref = db.collection("games").document(game_id)
    game_doc = game_ref.get()

    if not game_doc.exists:
        return "Game not found", 404

    game_data = game_doc.to_dict()

    if game_data.get("status") != "finished":
        return "Game is not finished", 400

    leaderboard = game_data.get("leaderboard") or []
    winner_id = game_data.get("winner")
    winner = None

    for player in leaderboard:
        if player.get("player_id") == winner_id:
            winner = player
            break

    return render_template(
        "results.html",
        game_id=game_id,
        winner=winner,
        leaderboard=leaderboard,
        page_data={
            "firebaseConfig": get_firebase_web_config(),
            "results": {
                "gameId": game_id
            }
        }
    )

@app.route("/api/games/<game_id>/play-again", methods=["POST"])
def play_again(game_id):
    data = request.get_json(silent=True) or {}
    player_id = data.get("player_id")
    old_game_ref = db.collection("games").document(game_id)

    if not player_id:
        return jsonify({
            "success": False,
            "error": "Missing player ID"
        }), 400

    old_player_ref = old_game_ref.collection("players").document(player_id)
    old_game_doc = old_game_ref.get()

    if not old_game_doc.exists:
        return jsonify({
            "success": False,
            "error": "Game not found"
        }), 404

    old_game_data = old_game_doc.to_dict()
    is_host = player_id == old_game_data.get("host_player_id")

    if is_host:
        new_game_id = generate_game_id()
        new_game_ref = db.collection("games").document(new_game_id)
        new_host_ref = new_game_ref.collection("players").document()
        transaction = db.transaction()
        result = create_rematch_transaction(
            transaction,
            old_game_ref,
            old_player_ref,
            new_game_ref,
            new_host_ref,
            player_id
        )

        if not result["success"]:
            return jsonify({
                "success": False,
                "error": result["error"]
            }), result["status_code"]

        rematch_game_ref = db.collection("games").document(result["game_id"])

        if result["created"]:
            logger.info(
                "GAME_CREATED game_id=%s category=%s question_count=%s",
                result["game_id"],
                old_game_data.get("category"),
                old_game_data.get("question_count")
            )
            try:
                task_name = enqueue_question_generation_task(
                    result["game_id"]
                )
                rematch_game_ref.update({
                    "generation_task_name": task_name,
                    "question_generation_enqueued_at": firestore.SERVER_TIMESTAMP
                })
            except Exception as exc:
                print(
                    f"Could not enqueue play-again generation task: {exc}",
                    flush=True
                )
                traceback.print_exc()
                rematch_game_ref.update({
                    "questions_ready": False,
                    "question_generation_status": "failed",
                    "question_generation_error": get_safe_generation_error(exc)
                })

        return jsonify({
            "success": True,
            "waiting": False,
            "game_id": result["game_id"],
            "player_id": result["player_id"]
        })

    new_player_id = old_game_ref.collection("players").document().id
    transaction = db.transaction()
    result = join_rematch_transaction(
        transaction,
        old_game_ref,
        old_player_ref,
        new_player_id
    )

    if not result["success"]:
        return jsonify({
            "success": False,
            "error": result["error"]
        }), result["status_code"]

    if result.get("waiting"):
        return jsonify({
            "success": True,
            "waiting": True
        })

    return jsonify({
        "success": True,
        "waiting": False,
        "game_id": result["game_id"],
        "player_id": result["player_id"]
    })

def firestore_event_value_to_python(value):
    if not isinstance(value, dict):
        return None

    if "nullValue" in value:
        return None
    if "booleanValue" in value:
        return bool(value["booleanValue"])
    if "integerValue" in value:
        try:
            return int(value["integerValue"])
        except (TypeError, ValueError):
            return value["integerValue"]
    if "doubleValue" in value:
        try:
            return float(value["doubleValue"])
        except (TypeError, ValueError):
            return value["doubleValue"]
    if "timestampValue" in value:
        timestamp_value = value["timestampValue"]

        if isinstance(timestamp_value, str):
            try:
                return datetime.fromisoformat(
                    timestamp_value.replace("Z", "+00:00")
                )
            except ValueError:
                pass

        return timestamp_value
    if "stringValue" in value:
        return value["stringValue"]
    if "bytesValue" in value:
        return value["bytesValue"]
    if "referenceValue" in value:
        return value["referenceValue"]
    if "geoPointValue" in value:
        return value["geoPointValue"]
    if "arrayValue" in value:
        array_value = value.get("arrayValue") or {}
        return [
            firestore_event_value_to_python(item)
            for item in array_value.get("values", [])
        ]
    if "mapValue" in value:
        map_value = value.get("mapValue") or {}
        return {
            key: firestore_event_value_to_python(item)
            for key, item in map_value.get("fields", {}).items()
        }

    return None


def firestore_event_document_to_dict(document):
    if not isinstance(document, dict):
        return {}

    return {
        key: firestore_event_value_to_python(value)
        for key, value in document.get("fields", {}).items()
    }


def get_event_game_id(document):
    document_name = document.get("name", "") if isinstance(document, dict) else ""
    document_path = document_name.partition("/documents/")[2]
    path_parts = document_path.split("/") if document_path else []

    if len(path_parts) == 2 and path_parts[0] == "games":
        return path_parts[1]

    return None


def get_firestore_event_data():
    if request.mimetype == "application/protobuf":
        firestore_payload = firestore_event_data.DocumentEventData()

        try:
            firestore_payload._pb.ParseFromString(request.get_data())
        except DecodeError:
            return None

        return MessageToDict(firestore_payload._pb)

    event = request.get_json(silent=True) or {}
    event_data = event.get("data", event)
    return event_data if isinstance(event_data, dict) else None


@app.route("/events/game-finished", methods=["POST"])
def game_finished_event():
    logger.info("EVENTARC_GAME_UPDATE_RECEIVED")
    event_data = get_firestore_event_data()

    if not isinstance(event_data, dict):
        logger.warning("EVENTARC_GAME_IGNORED reason=malformed_payload")
        return "", 204

    old_document = event_data.get("oldValue") or {}
    new_document = event_data.get("value") or {}
    old_game = firestore_event_document_to_dict(old_document)
    new_game = firestore_event_document_to_dict(new_document)
    old_status = old_game.get("status")
    new_status = new_game.get("status")

    if new_status != "finished" or old_status == "finished":
        logger.info("EVENTARC_GAME_IGNORED reason=non_finished_transition")
        return "", 204

    game_id = get_event_game_id(new_document)

    if not game_id:
        logger.warning("EVENTARC_GAME_IGNORED reason=invalid_game_path")
        return "", 204

    stats = {
        "game_id": game_id,
        "category": new_game.get("category"),
        "question_count": new_game.get("question_count"),
        "winner": new_game.get("winner"),
        "leaderboard": new_game.get("leaderboard") or [],
        "finished_at": new_game.get("finished_at"),
        "processed_at": firestore.SERVER_TIMESTAMP
    }

    if "player_count" in new_game:
        stats["players_count"] = new_game["player_count"]

    try:
        db.collection("game_stats").document(game_id).set(
            stats,
            merge=True
        )
    except Exception:
        logger.exception(
            "EVENTARC_GAME_FAILED game_id=%s",
            game_id
        )
        return "", 500

    logger.info("EVENTARC_GAME_PROCESSED game_id=%s", game_id)
    return "", 204

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080, debug=True)
