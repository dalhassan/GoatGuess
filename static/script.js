let selectedCategory = null;
let selectedQuestions = null;
let createGameSubmitting = false;

function showCreateGame() {
    window.location.href = "/create";
}

function selectCategory(category) {
    selectedCategory = category;

    document
        .querySelectorAll("[data-category]")
        .forEach(button => {
            button.classList.toggle(
                "is-selected",
                button.dataset.category === category
            );
        });
}

function selectQuestions(number) {
    selectedQuestions = number;

    document
        .querySelectorAll("[data-questions]")
        .forEach(button => {
            button.classList.toggle(
                "is-selected",
                button.dataset.questions === String(number)
            );
        });
}

async function createGame() {
    if (createGameSubmitting) {
        return;
    }

    const hostNameInput = document.getElementById("hostName");
    const hostName = hostNameInput ? hostNameInput.value.trim() : "";

    if (!hostName) {
        alert("Enter your host name.");
        return;
    }

    if (!selectedCategory || !selectedQuestions) {
        alert("Choose a category and number of questions!");
        return;
    }

    createGameSubmitting = true;

    try {
        const response = await fetch("/api/games", {
            method: "POST",

            headers: {
                "Content-Type": "application/json"
            },

            body: JSON.stringify({
                host_name: hostName,
                category: selectedCategory,
                question_count: selectedQuestions
            })
        });

        const data = await response.json();

        if (data.success) {
            setCurrentPlayerId(data.host_player_id);
            window.location.href = "/game/" + data.game_id;
            return;
        }

        alert(data.error || "Could not create the game.");
        createGameSubmitting = false;
    } catch (error) {
        console.error("Create game request failed:", error);
        alert("Could not create the game. Check the Flask terminal and browser console.");
        createGameSubmitting = false;
    }
}

async function joinGame() {
    const joinPage = document.getElementById("joinPage");
    const sharedGameId = joinPage ? joinPage.dataset.gameId : "";
    const manualGameIdInput = document.getElementById("gameId");
    const gameId = sharedGameId || (
        manualGameIdInput
            ? manualGameIdInput.value.trim().toUpperCase()
            : ""
    );

    const playerNameInput = document.getElementById("playerName");
    const playerName = playerNameInput ? playerNameInput.value.trim() : "";

    if (!gameId || !playerName) {
        alert(sharedGameId ? "Enter your name." : "Enter game code and your name.");
        return;
    }

    const response = await fetch(
        "/api/games/" + gameId + "/join",
        {
            method: "POST",

            headers: {
                "Content-Type": "application/json"
            },

            body: JSON.stringify({
                name: playerName
            })
        }
    );

    const data = await response.json();

    if (data.success) {

        setCurrentPlayerId(data.player_id);

        window.location.href = "/game/" + gameId;

    } else {

        alert(data.error);

    }
}

let firebaseDb = null;
let playersUnsubscribe = null;
let lobbyStatusUnsubscribe = null;
let gameStatusUnsubscribe = null;
let quizPlayerUnsubscribe = null;
let rematchUnsubscribe = null;
let startGameSubmitting = false;
let rematchJoinSubmitting = false;
let currentLobbyGameData = null;
let currentLobbyPlayers = [];

window.GoatGuess = window.GoatGuess || {};

function loadPageData() {
    const pageDataElement = document.getElementById("goatguess-page-data");

    if (!pageDataElement) {
        return;
    }

    const rawPageData = pageDataElement.textContent.trim();

    if (!rawPageData) {
        return;
    }

    try {
        window.GoatGuess = {
            ...window.GoatGuess,
            ...JSON.parse(rawPageData)
        };
    } catch (error) {
        console.error("Could not parse GoatGuess page data:", error);
    }
}

function setCurrentPlayerId(playerId) {
    localStorage.setItem("player_id", playerId);
    sessionStorage.setItem("player_id", playerId);
}

function getCurrentPlayerId() {
    return sessionStorage.getItem("player_id") || localStorage.getItem("player_id");
}

function clearCurrentPlayerId() {
    sessionStorage.removeItem("player_id");
    localStorage.removeItem("player_id");
}

function getGoatGuessData() {
    return window.GoatGuess || {};
}

function getFirebaseConfig() {
    return getGoatGuessData().firebaseConfig || {};
}

function getLobbyData() {
    return getGoatGuessData().lobby || {};
}

function getQuizData() {
    return getGoatGuessData().quiz || {};
}

function getQuizQuestions() {
    const quizQuestions = getQuizData().questions;
    return Array.isArray(quizQuestions) ? quizQuestions : [];
}

function getQuizGameId() {
    return getQuizData().gameId || "";
}

function getResultsData() {
    return getGoatGuessData().results || {};
}

function getResultsGameId() {
    return getResultsData().gameId || "";
}

function getRealtimeDb() {
    if (firebaseDb) {
        return firebaseDb;
    }

    const firebaseConfig = getFirebaseConfig();

    if (
        typeof firebase === "undefined" ||
        !firebaseConfig.apiKey ||
        !firebaseConfig.projectId
    ) {
        console.error("Firebase Web config is missing. Set FIREBASE_API_KEY for realtime browser listeners.");
        return null;
    }

    if (!firebase.apps.length) {
        firebase.initializeApp(firebaseConfig);
    }

    firebaseDb = firebase.firestore();
    return firebaseDb;
}

async function refreshPlayers() {

    const playersList = document.getElementById("playersList");

    if (!playersList) {
        return;
    }

    const gameId = playersList.dataset.gameId;

    const response = await fetch(
        "/api/games/" + gameId + "/players"
    );

    const data = await response.json();

    if (!data.success) {
        return;
    }

    currentLobbyPlayers = data.players;
    renderLobbyPlayers(currentLobbyPlayers);
}

function renderLobbyPlayers(players) {
    const playersList = document.getElementById("playersList");
    const playerCount = document.getElementById("playerCount");
    const roomFullBadge = document.getElementById("roomFullBadge");

    if (!playersList) {
        return;
    }

    const maxPlayers = 30;

    if (playerCount) {
        playerCount.textContent = players.length;
    }

    if (roomFullBadge) {
        roomFullBadge.hidden = players.length < maxPlayers;
    }

    if (players.length === 0) {
        playersList.innerHTML = "<li>Waiting for players...</li>";
        return;
    }

    const startButton = document.getElementById("startGameBtn");
    const hostPlayerId = currentLobbyGameData
        ? currentLobbyGameData.host_player_id
        : startButton ? startButton.dataset.hostPlayerId : null;

    playersList.innerHTML = players
        .map(player => {
            const playerId = player.id || player.player_id;
            const hostBadge = playerId === hostPlayerId
                ? '<strong class="host-badge">HOST</strong>'
                : "";

            return `<li><span>${player.name}</span>${hostBadge}</li>`;
        })
        .join("");
}

function copyShareLink() {
    const shareLink = document.getElementById("shareLink");

    if (!shareLink) {
        return;
    }

    updateShareLink();
    navigator.clipboard.writeText(shareLink.href);
}

function getJoinUrl(gameId) {
    return window.location.origin + "/game/" + encodeURIComponent(gameId) + "/join";
}

function updateShareLink() {
    const shareLink = document.getElementById("shareLink");
    const playersList = document.getElementById("playersList");

    if (!shareLink || !playersList) {
        return;
    }

    const gameId = playersList.dataset.gameId;
    const shareUrl = getJoinUrl(gameId);

    shareLink.href = shareUrl;
    shareLink.textContent = shareUrl;
}

function initLobbyQrCode() {
    const qrContainer = document.getElementById("lobbyQrCode");

    if (!qrContainer) {
        return;
    }

    const fallback = document.getElementById("qrJoinFallback");
    const gameId = getLobbyData().gameId || qrContainer.dataset.gameId;

    try {
        if (!gameId || typeof QRCode === "undefined") {
            throw new Error("QR generator unavailable");
        }

        qrContainer.innerHTML = "";
        new QRCode(qrContainer, {
            text: getJoinUrl(gameId),
            width: 220,
            height: 220,
            colorDark: "#07110d",
            colorLight: "#ffffff",
            correctLevel: QRCode.CorrectLevel.M
        });

        if (fallback) {
            fallback.hidden = true;
        }
    } catch (error) {
        console.error("Could not generate lobby QR code.");
        qrContainer.hidden = true;
        if (fallback) {
            fallback.hidden = false;
        }
    }
}

function startLobbyRealtimeListeners() {
    const lobbyStatus = document.getElementById("lobbyStatus");
    const playersList = document.getElementById("playersList");

    if (!lobbyStatus || !playersList || playersUnsubscribe || lobbyStatusUnsubscribe) {
        return;
    }

    updateShareLink();

    const db = getRealtimeDb();

    if (!db) {
        refreshPlayers();
        return;
    }

    const gameId = lobbyStatus.dataset.gameId;

    playersUnsubscribe = db
        .collection("games")
        .doc(gameId)
        .collection("players")
        .onSnapshot(snapshot => {
            const players = [];

            snapshot.forEach(doc => {
                const player = doc.data();
                players.push({
                    id: doc.id,
                    name: player.name
                });
            });

            currentLobbyPlayers = players;
            renderLobbyPlayers(currentLobbyPlayers);
        }, error => {
            console.error("Players realtime listener error:", error);
            refreshPlayers();
        });

    lobbyStatusUnsubscribe = db
        .collection("games")
        .doc(gameId)
        .onSnapshot(snapshot => {
            if (!snapshot.exists) {
                return;
            }

            const gameData = snapshot.data();
            currentLobbyGameData = gameData;
            updateHostControls(gameData);
            handleGameStatus(gameId, gameData, lobbyStatus);
        }, error => {
            console.error("Lobby status listener failed:", error);
        });
}

function handleGameStatus(gameId, gameData, statusElement) {
    const status = gameData.status;

    if (statusElement) {
        if (
            status === "waiting" &&
            !gameData.questions_ready &&
            ["queued", "generating"].includes(gameData.question_generation_status)
        ) {
            statusElement.textContent = "Preparing questions...";
        } else if (status === "waiting" && gameData.questions_ready) {
            statusElement.textContent = "Questions ready";
        } else if (gameData.question_generation_status === "failed") {
            statusElement.textContent = "Question preparation failed";
        } else {
            statusElement.textContent = status;
        }
    }

    if (status === "playing") {
        window.location.href = "/game/" + gameId + "/quiz";
    }

    if (status === "finished") {
        setAnswerButtonsDisabled(true);
        window.location.href = "/game/" + gameId + "/results";
    }
}

function updateHostControls(gameData) {
    const startButton = document.getElementById("startGameBtn");
    const waitingMessage = document.getElementById("hostWaitingMessage");
    const generatingMessage = document.getElementById("generatingMessage");
    const readyMessage = document.getElementById("questionsReadyMessage");
    const errorMessage = document.getElementById("generationErrorMessage");

    if (
        !startButton ||
        !waitingMessage ||
        !generatingMessage ||
        !readyMessage ||
        !errorMessage
    ) {
        return;
    }

    const currentPlayerId = getCurrentPlayerId();
    const isHost = currentPlayerId && currentPlayerId === gameData.host_player_id;
    const isWaiting = gameData.status === "waiting";
    const generationStatus = gameData.question_generation_status || "queued";
    const questionsReady = gameData.questions_ready === true;
    const isPreparing = !questionsReady && ["queued", "generating"].includes(generationStatus);
    const generationFailed = generationStatus === "failed";
    const canStart = isHost && isWaiting && questionsReady && !startGameSubmitting;

    startButton.hidden = !isHost || !isWaiting;
    startButton.disabled = !canStart;
    if (!startGameSubmitting) {
        startButton.textContent = "START GAME";
    }
    waitingMessage.hidden = isHost || !isWaiting;
    generatingMessage.hidden = !isHost || !isWaiting || !isPreparing;
    readyMessage.hidden = !isHost || !isWaiting || !questionsReady;
    errorMessage.hidden = !isHost || !isWaiting || !generationFailed;

    if (generationFailed) {
        errorMessage.textContent = gameData.question_generation_error
            ? "Could not prepare questions: " + gameData.question_generation_error
            : "Could not prepare questions.";
    }
}

function initStartGameButton() {
    const button = document.getElementById("startGameBtn");

    if (!button || button.dataset.listenerAttached === "true") {
        return;
    }

    updateHostControls({
        host_player_id: button.dataset.hostPlayerId,
        status: "waiting",
        questions_ready: false,
        question_generation_status: "queued"
    });

    button.dataset.listenerAttached = "true";

    button.addEventListener("click", () => {
        startGame(button.dataset.gameId);
    });
}

async function startGame(gameId) {
    const button = document.getElementById("startGameBtn");

    if (startGameSubmitting || button.disabled) {
        return;
    }

    startGameSubmitting = true;
    button.disabled = true;
    button.textContent = "STARTING...";
    const playerId = getCurrentPlayerId();

    try {
        const response = await fetch(
            "/api/games/" + gameId + "/start",
            {
                method: "POST",
                headers: {
                    "Content-Type": "application/json"
                },
                body: JSON.stringify({
                    player_id: playerId
                })
            }
        );

        const data = await response.json();

        if (!response.ok || !data.success) {
            console.error("Start game failed:", data);
            alert(data.error || "Could not start the game.");
            startGameSubmitting = false;
            updateHostControls(currentLobbyGameData || {
                host_player_id: button.dataset.hostPlayerId,
                status: "waiting",
                questions_ready: false,
                question_generation_status: "queued"
            });
            button.textContent = "START GAME";
            return;
        }

        button.textContent = "PLAYING...";
        window.location.href = "/game/" + gameId + "/quiz";
    } catch (error) {
        console.error("Start game request failed:", error);
        alert("Could not start the game. Check the browser console and Flask terminal for details.");
        startGameSubmitting = false;
        updateHostControls(currentLobbyGameData || {
            host_player_id: button.dataset.hostPlayerId,
            status: "waiting",
            questions_ready: false,
            question_generation_status: "queued"
        });
        button.textContent = "START GAME";
    }
}

let currentQuestionIndex = 0;
let answerSubmitting = false;
let currentPlayerAnsweredQuestionIndex = null;
let quizTimerAnimationFrame = null;
let advanceSubmittingForIndex = null;
let currentAnswerFeedbackMessage = "";
let currentAnswerFeedbackIsCorrect = null;
let selectedAnswerButton = null;

function getQuizQuestionSeconds() {
    const questionSeconds = Number(getQuizData().questionSeconds);
    return Number.isFinite(questionSeconds) && questionSeconds > 0
        ? questionSeconds
        : 15;
}

function showQuestion(questionIndex = currentQuestionIndex) {
    const questionNumber = document.getElementById("questionNumber");
    const emojiClue = document.getElementById("emojiClue");
    const answerOptions = document.getElementById("answerOptions");
    const quizQuestions = getQuizQuestions();

    if (!questionNumber || !emojiClue || !answerOptions) {
        return;
    }

    currentQuestionIndex = questionIndex;

    if (currentQuestionIndex >= quizQuestions.length) {
        questionNumber.textContent = "";
        emojiClue.textContent = "Quiz finished!";
        answerOptions.innerHTML = "";
        return;
    }

    const question = quizQuestions[currentQuestionIndex];

    questionNumber.textContent =
        "Question " + (currentQuestionIndex + 1) + " / " + quizQuestions.length;
    emojiClue.textContent = question.emojis;

    answerOptions.innerHTML = "";
    selectedAnswerButton = null;
    showAnswerFeedback("");

    question.options.forEach(option => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "answer-btn";
        button.textContent = option;
        button.addEventListener("click", () => answerQuestion(option, button));
        answerOptions.appendChild(button);
    });
}

function firestoreTimestampToMillis(timestamp) {
    if (!timestamp) {
        return Date.now();
    }

    if (typeof timestamp.toMillis === "function") {
        return timestamp.toMillis();
    }

    if (typeof timestamp.seconds === "number") {
        return (timestamp.seconds * 1000) + Math.floor((timestamp.nanoseconds || 0) / 1000000);
    }

    return Date.now();
}

function updateTimerDisplay(value) {
    const timerValue = document.getElementById("timerValue");
    const timerTrack = document.querySelector(".timer-track");

    if (timerValue) {
        timerValue.textContent = String(value);
    }

    if (timerTrack) {
        timerTrack.setAttribute(
            "aria-label",
            value + " seconds remaining"
        );
    }
}

function updateTimerBar(percentRemaining) {
    const timerFill = document.getElementById("quizProgress");

    if (timerFill) {
        timerFill.style.width = percentRemaining + "%";
    }
}

function startQuestionTimer(questionStartedAt, questionIndex) {
    const startedAtMs = firestoreTimestampToMillis(questionStartedAt);
    const questionSeconds = getQuizQuestionSeconds();

    if (quizTimerAnimationFrame) {
        cancelAnimationFrame(quizTimerAnimationFrame);
        quizTimerAnimationFrame = null;
    }

    function tick() {
        const elapsedMs = Date.now() - startedAtMs;
        const remainingMs = Math.max(
            0,
            (questionSeconds * 1000) - elapsedMs
        );
        const remaining = Math.max(
            0,
            Math.ceil(remainingMs / 1000)
        );
        const percentRemaining = Math.max(
            0,
            Math.min(100, (remainingMs / (questionSeconds * 1000)) * 100)
        );

        updateTimerDisplay(remaining);
        updateTimerBar(percentRemaining);

        if (remainingMs <= 0) {
            quizTimerAnimationFrame = null;
            setAnswerButtonsDisabled(true);
            if (!currentAnswerFeedbackMessage) {
                showAnswerFeedback("Waiting for next question...");
            }
            advanceQuestion(questionIndex);
            return;
        }

        quizTimerAnimationFrame = requestAnimationFrame(tick);
    }

    tick();
}

async function advanceQuestion(questionIndex) {
    if (advanceSubmittingForIndex === questionIndex) {
        return;
    }

    const gameId = getQuizGameId();

    if (!gameId) {
        return;
    }

    advanceSubmittingForIndex = questionIndex;

    try {
        const response = await fetch(
            "/api/games/" + gameId + "/advance",
            {
                method: "POST",
                headers: {
                    "Content-Type": "application/json"
                },
                body: JSON.stringify({
                    question_index: questionIndex
                })
            }
        );
        const data = await response.json();

        if (!response.ok || !data.success) {
            console.error("Advance question failed:", data);
            advanceSubmittingForIndex = null;

            if (data.error === "Question timer has not expired") {
                window.setTimeout(() => advanceQuestion(questionIndex), 750);
            }
        }
    } catch (error) {
        console.error("Advance question request failed:", error);
        advanceSubmittingForIndex = null;
        window.setTimeout(() => advanceQuestion(questionIndex), 1000);
    }
}

function syncQuestionFromGame(gameData) {
    const nextQuestionIndex = Number.isInteger(gameData.current_question_index)
        ? gameData.current_question_index
        : 0;
    const questionChanged = nextQuestionIndex !== currentQuestionIndex;

    if (questionChanged) {
        answerSubmitting = false;
        advanceSubmittingForIndex = null;
        currentAnswerFeedbackMessage = "";
        currentAnswerFeedbackIsCorrect = null;
        showQuestion(nextQuestionIndex);
    }

    const alreadyAnswered = currentPlayerAnsweredQuestionIndex === nextQuestionIndex;

    setAnswerButtonsDisabled(alreadyAnswered || answerSubmitting);

    if (alreadyAnswered) {
        if (currentAnswerFeedbackMessage) {
            showAnswerFeedback(
                currentAnswerFeedbackMessage,
                currentAnswerFeedbackIsCorrect
            );
        } else {
            showAnswerFeedback("Waiting for next question...");
        }
    }

    startQuestionTimer(gameData.question_started_at, nextQuestionIndex);
}

function updateScoreDisplay(score) {
    const scoreValue = document.getElementById("scoreValue");

    if (scoreValue) {
        scoreValue.textContent = score;
    }
}

function showAnswerFeedback(message, isCorrect) {
    const feedback = document.getElementById("answerFeedback");

    if (!feedback) {
        return;
    }

    feedback.textContent = message;
    feedback.classList.toggle("is-correct", Boolean(isCorrect));
    feedback.classList.toggle("is-wrong", message !== "" && !isCorrect);
}

function markSelectedAnswer(button) {
    selectedAnswerButton = button;

    document
        .querySelectorAll("#answerOptions button")
        .forEach(answerButton => {
            answerButton.classList.remove("is-selected", "is-correct", "is-wrong");
        });

    if (selectedAnswerButton) {
        selectedAnswerButton.classList.add("is-selected");
    }
}

function markSelectedAnswerResult(isCorrect) {
    if (!selectedAnswerButton) {
        return;
    }

    selectedAnswerButton.classList.remove("is-selected", "is-correct", "is-wrong");
    selectedAnswerButton.classList.add(isCorrect ? "is-correct" : "is-wrong");
}

function clearSelectedAnswer() {
    if (selectedAnswerButton) {
        selectedAnswerButton.classList.remove("is-selected", "is-correct", "is-wrong");
    }

    selectedAnswerButton = null;
}

async function answerQuestion(selectedAnswer, selectedButton) {
    if (answerSubmitting) {
        return;
    }

    const gameId = getQuizGameId();
    const playerId = getCurrentPlayerId();

    if (!gameId) {
        alert("Missing game ID. Please rejoin the game.");
        return;
    }

    if (!playerId) {
        alert("Missing player ID. Please join the game again.");
        return;
    }

    markSelectedAnswer(selectedButton);
    answerSubmitting = true;
    setAnswerButtonsDisabled(true);

    try {
        const response = await fetch(
            "/api/games/" + gameId + "/players/" + playerId + "/answer",
            {
                method: "POST",
                headers: {
                    "Content-Type": "application/json"
                },
                body: JSON.stringify({
                    question_index: currentQuestionIndex,
                    selected_answer: selectedAnswer
                })
            }
        );

        const data = await response.json();

        if (!response.ok || !data.success) {
            console.error("Answer submission failed:", data);
            if (data.error === "Game has finished") {
                answerSubmitting = true;
                setAnswerButtonsDisabled(true);
                window.location.href = "/game/" + gameId + "/results";
                return;
            }

            if (
                data.error === "Question time has expired" ||
                data.error === "This question is no longer active" ||
                data.error === "You already answered this question"
            ) {
                showAnswerFeedback(data.error);
                setAnswerButtonsDisabled(true);
                return;
            }

            alert(data.error || "Could not submit your answer.");
            answerSubmitting = false;
            clearSelectedAnswer();
            setAnswerButtonsDisabled(false);
            return;
        }

        currentPlayerAnsweredQuestionIndex = currentQuestionIndex;
        updateScoreDisplay(data.score);
        currentAnswerFeedbackMessage = data.correct
            ? "\u2713 CORRECT"
            : "\u2715 WRONG";
        currentAnswerFeedbackIsCorrect = data.correct;
        markSelectedAnswerResult(data.correct);
        showAnswerFeedback(currentAnswerFeedbackMessage, data.correct);
        setAnswerButtonsDisabled(true);
    } catch (error) {
        console.error("Answer request failed:", error);
        alert("Could not submit your answer. Check the browser console and Flask terminal for details.");
        answerSubmitting = false;
        clearSelectedAnswer();
        setAnswerButtonsDisabled(false);
    }
}

function setAnswerButtonsDisabled(disabled) {
    document
        .querySelectorAll("#answerOptions button")
        .forEach(button => {
            button.disabled = disabled;
        });
}

function startGameStatusListener() {
    const answerOptions = document.getElementById("answerOptions");
    const gameId = getQuizGameId();

    if (!answerOptions || !gameId || gameStatusUnsubscribe) {
        return;
    }

    const db = getRealtimeDb();

    if (!db) {
        return;
    }

    gameStatusUnsubscribe = db
        .collection("games")
        .doc(gameId)
        .onSnapshot(snapshot => {
            if (!snapshot.exists) {
                return;
            }

            const gameData = snapshot.data();
            const status = gameData.status;

            if (status === "finished") {
                answerSubmitting = true;
                setAnswerButtonsDisabled(true);
                window.location.href = "/game/" + gameId + "/results";
                return;
            }

            if (status === "playing") {
                syncQuestionFromGame(gameData);
            }
        }, error => {
            console.error("Game status listener failed:", error);
        });
}

function startQuizPlayerListener() {
    const scoreValue = document.getElementById("scoreValue");
    const gameId = getQuizGameId();

    if (!scoreValue || !gameId || quizPlayerUnsubscribe) {
        return;
    }

    const playerId = getCurrentPlayerId();

    if (!playerId) {
        return;
    }

    const db = getRealtimeDb();

    if (!db) {
        return;
    }

    quizPlayerUnsubscribe = db
        .collection("games")
        .doc(gameId)
        .collection("players")
        .doc(playerId)
        .onSnapshot(snapshot => {
            if (!snapshot.exists) {
                return;
            }

            const playerData = snapshot.data();
            currentPlayerAnsweredQuestionIndex = Number.isInteger(
                playerData.answered_question_index
            )
                ? playerData.answered_question_index
                : null;

            updateScoreDisplay(playerData.score || 0);

            if (currentPlayerAnsweredQuestionIndex === currentQuestionIndex) {
                setAnswerButtonsDisabled(true);
                if (currentAnswerFeedbackMessage) {
                    showAnswerFeedback(
                        currentAnswerFeedbackMessage,
                        currentAnswerFeedbackIsCorrect
                    );
                } else {
                    showAnswerFeedback("Waiting for next question...");
                }
            }
        }, error => {
            console.error("Player score listener failed:", error);
        });
}

function initResultsPage() {
    const resultsPage = document.querySelector(".results-page");

    if (!resultsPage) {
        return;
    }

    const currentPlayerId = getCurrentPlayerId();
    const playAgainButton = document.getElementById("playAgainBtn");

    document
        .querySelectorAll(".you-badge")
        .forEach(badge => {
            badge.hidden = badge.dataset.playerId !== currentPlayerId;
    });

    if (playAgainButton) {
        playAgainButton.addEventListener("click", () => {
            playAgain(getResultsGameId() || resultsPage.dataset.gameId);
        });
    }
}

function showRematchStatus(message) {
    const rematchStatus = document.getElementById("rematchStatus");

    if (!rematchStatus) {
        return;
    }

    rematchStatus.textContent = message;
    rematchStatus.hidden = !message;
}

function enterRematch(gameId, playerId) {
    if (!gameId || !playerId) {
        throw new Error("Rematch response is missing game or player data.");
    }

    setCurrentPlayerId(playerId);
    window.location.href = "/game/" + gameId;
}

async function requestRematch(gameId, playerId) {
    const response = await fetch(
        "/api/games/" + gameId + "/play-again",
        {
            method: "POST",
            headers: {
                "Content-Type": "application/json"
            },
            body: JSON.stringify({
                player_id: playerId
            })
        }
    );
    const data = await response.json();

    if (!response.ok || !data.success) {
        throw new Error(data.error || "Could not join the rematch.");
    }

    return data;
}

function startRematchListener(gameId, playerId) {
    if (rematchUnsubscribe) {
        return;
    }

    const db = getRealtimeDb();

    if (!db) {
        showRematchStatus("Could not connect while waiting for the host.");
        const playAgainButton = document.getElementById("playAgainBtn");
        if (playAgainButton) {
            playAgainButton.disabled = false;
            playAgainButton.textContent = "PLAY AGAIN";
        }
        return;
    }

    rematchUnsubscribe = db
        .collection("games")
        .doc(gameId)
        .onSnapshot(snapshot => {
            if (
                !snapshot.exists ||
                !snapshot.data().rematch_game_id ||
                rematchJoinSubmitting
            ) {
                return;
            }

            rematchJoinSubmitting = true;
            showRematchStatus("Joining the new lobby...");

            requestRematch(gameId, playerId)
                .then(data => enterRematch(data.game_id, data.player_id))
                .catch(error => {
                    console.error("Rematch join failed:", error);
                    showRematchStatus(error.message);
                    rematchJoinSubmitting = false;
                    if (rematchUnsubscribe) {
                        rematchUnsubscribe();
                        rematchUnsubscribe = null;
                    }
                    const playAgainButton = document.getElementById("playAgainBtn");
                    if (playAgainButton) {
                        playAgainButton.disabled = false;
                        playAgainButton.textContent = "PLAY AGAIN";
                    }
                });
        }, error => {
            console.error("Rematch realtime listener failed:", error);
            showRematchStatus("Could not keep waiting for the host.");
            if (rematchUnsubscribe) {
                rematchUnsubscribe();
                rematchUnsubscribe = null;
            }
            const playAgainButton = document.getElementById("playAgainBtn");
            if (playAgainButton) {
                playAgainButton.disabled = false;
                playAgainButton.textContent = "PLAY AGAIN";
            }
        });
}

async function playAgain(gameId) {
    const playAgainButton = document.getElementById("playAgainBtn");
    const playerId = getCurrentPlayerId();

    if (!playerId) {
        alert("Missing player ID. Please go back home and create a new game.");
        return;
    }

    if (rematchJoinSubmitting || rematchUnsubscribe) {
        return;
    }

    rematchJoinSubmitting = true;

    if (playAgainButton) {
        playAgainButton.disabled = true;
        playAgainButton.textContent = "PLEASE WAIT...";
    }

    try {
        const data = await requestRematch(gameId, playerId);

        if (data.waiting) {
            rematchJoinSubmitting = false;
            showRematchStatus("Waiting for host to start another round...");
            if (playAgainButton) {
                playAgainButton.textContent = "WAITING FOR HOST";
            }
            startRematchListener(gameId, playerId);
            return;
        }

        enterRematch(data.game_id, data.player_id);
    } catch (error) {
        console.error("Play again request failed:", error);
        alert(error.message || "Could not start another round.");
        rematchJoinSubmitting = false;
        if (playAgainButton) {
            playAgainButton.disabled = false;
            playAgainButton.textContent = "PLAY AGAIN";
        }
    }
}

function goBackHome() {
    clearCurrentPlayerId();
    window.location.href = "/";
}

function cleanupRealtimeListeners() {
    if (playersUnsubscribe) {
        playersUnsubscribe();
        playersUnsubscribe = null;
    }

    if (lobbyStatusUnsubscribe) {
        lobbyStatusUnsubscribe();
        lobbyStatusUnsubscribe = null;
    }

    if (gameStatusUnsubscribe) {
        gameStatusUnsubscribe();
        gameStatusUnsubscribe = null;
    }

    if (quizPlayerUnsubscribe) {
        quizPlayerUnsubscribe();
        quizPlayerUnsubscribe = null;
    }

    if (rematchUnsubscribe) {
        rematchUnsubscribe();
        rematchUnsubscribe = null;
    }

    if (quizTimerAnimationFrame) {
        cancelAnimationFrame(quizTimerAnimationFrame);
        quizTimerAnimationFrame = null;
    }
}

window.addEventListener("beforeunload", cleanupRealtimeListeners);

function initCurrentPage() {
    loadPageData();

    if (document.querySelector(".lobby-page")) {
        initLobbyQrCode();
        initStartGameButton();
        startLobbyRealtimeListeners();
    }

    if (document.querySelector(".quiz-page")) {
        showQuestion();
        startGameStatusListener();
        startQuizPlayerListener();
    }

    if (document.querySelector(".results-page")) {
        initResultsPage();
    }
}

initCurrentPage();
