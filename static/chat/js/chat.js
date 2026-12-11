// The assistant (meals/chat.py). The conversation is kept on the server, so it follows the person across pages;
// it's fetched the first time the panel opens on each page.
(function () {
    const panel = document.getElementById('chat-panel');
    if (!panel) return;
    const objs = {
        messages: document.getElementById('chat-messages'),
        emptyHint: document.getElementById('chat-empty-hint'),
        form: document.getElementById('chat-form'),
        input: document.getElementById('chat-input'),
        sendBtn: document.getElementById('chat-send-btn'),
        resetBtn: document.getElementById('chat-reset-btn'),
    };
    const chatUrl = panel.dataset.chatUrl;
    const csrfToken = panel.dataset.csrfToken;

    let loaded = false;
    let busy = false;

    const renderMarkdown = (element, text) => {
        element.innerHTML = DOMPurify.sanitize(marked.parse(text));
        element.querySelectorAll('table').forEach(table => table.classList.add('table', 'table-sm'));
    };

    const addBubble = role => {
        objs.emptyHint.hidden = true;
        const bubble = document.createElement('div');
        bubble.classList.add('chat-bubble', `chat-bubble-${role}`);
        objs.messages.appendChild(bubble);
        return bubble;
    };

    const scrollToBottom = () => { objs.messages.scrollTop = objs.messages.scrollHeight; };

    const setBusy = value => {
        busy = value;
        objs.sendBtn.disabled = value;
        objs.resetBtn.disabled = value;
    };

    const addError = (bubble, text) => {
        const error = document.createElement('div');
        error.classList.add('chat-failed', 'small', 'mt-1');
        error.textContent = text;
        bubble.appendChild(error);
    };

    const clearMessages = () => {
        objs.messages.querySelectorAll('.chat-bubble').forEach(bubble => bubble.remove());
        objs.emptyHint.hidden = false;
    };

    const post = (url, body, method = 'POST') => fetch(url, {
        method,
        headers: {'X-CSRFToken': csrfToken, 'Content-Type': 'application/json'},
        body: body === undefined ? undefined : JSON.stringify(body),
    });

    // A change the assistant proposed. Everything on the card comes from the server (built from the database, not
    // the model's text) and is shown as plain text. Nothing changes until the person clicks Confirm.
    const ACTION_STATUS_TEXT = {
        done: 'Done',
        failed: 'Not made',
        cancelled: 'Cancelled',
        expired: 'Expired, nothing changed',
        undone: 'Undone',
        running: 'Working…',
    };

    const renderAction = (card, action, message) => {
        card.replaceChildren();
        card.classList.add('chat-action');
        card.dataset.status = action.status;

        const summary = document.createElement('div');
        summary.classList.add('fw-semibold');
        summary.textContent = action.summary;
        card.appendChild(summary);

        if (action.lines.length) {
            const list = document.createElement('ul');
            list.classList.add('chat-action-lines', 'small');
            action.lines.forEach(line => {
                const item = document.createElement('li');
                item.textContent = line;
                list.appendChild(item);
            });
            card.appendChild(list);
        }
        if (action.note) {
            const note = document.createElement('div');
            note.classList.add('small', 'text-body-secondary', 'mt-1');
            note.textContent = action.note;
            card.appendChild(note);
        }
        if (action.status === 'done' && action.result) {
            const result = document.createElement('div');
            result.classList.add('small', 'chat-done', 'mt-1');
            result.textContent = action.result;
            card.appendChild(result);
        }
        const errorText = message || action.error;
        if (errorText) {
            const error = document.createElement('div');
            error.classList.add('small', 'chat-failed', 'mt-1');
            error.textContent = errorText;
            card.appendChild(error);
        }

        const footer = document.createElement('div');
        footer.classList.add('chat-action-footer');
        const button = (label, classes, decision) => {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = `btn btn-sm ${classes}`;
            btn.textContent = label;
            btn.addEventListener('click', () => decideAction(card, action, decision));
            footer.appendChild(btn);
        };
        if (action.status === 'pending') {
            button('Confirm', 'btn-primary', 'confirm');
            button('Cancel', 'btn-outline-secondary', 'cancel');
        } else {
            const status = document.createElement('span');
            status.classList.add('small', action.status === 'done' ? 'chat-done' : 'text-body-secondary');
            status.textContent = ACTION_STATUS_TEXT[action.status] || action.status;
            footer.appendChild(status);
            if (action.can_undo) {
                button('Undo', 'btn-outline-secondary', 'undo');
            }
        }
        if (action.link && action.link.href.startsWith('/') && !action.link.href.startsWith('//')) {
            const link = document.createElement('a');
            link.classList.add('chat-action-link', 'small');
            link.href = action.link.href;
            link.textContent = action.link.label;
            footer.appendChild(link);
        }
        card.appendChild(footer);
    };

    const addAction = (container, action) => {
        const card = document.createElement('div');
        container.appendChild(card);
        renderAction(card, action);
    };

    const decideAction = async (card, action, decision) => {
        card.querySelectorAll('button').forEach(btn => { btn.disabled = true; });
        if (decision === 'confirm' || decision === 'undo') {
            // Planning a week or picking a new recipe asks Claude, which takes a while.
            renderAction(card, {...action, status: 'running', can_undo: false});
            if (action.slow && decision === 'confirm') {
                card.querySelector('.chat-action-footer span').textContent = 'Working… this can take a minute or two';
            }
        }
        let message = null;
        try {
            const res = await post(`${chatUrl}actions/${action.id}/`, {decision});
            const data = await res.json().catch(() => ({}));
            if (res.ok) {
                action = data.action;
            } else {
                message = data.message || 'Something went wrong. Please try again.';
            }
        } catch (e) {
            message = 'Lost connection. Reload the page to see whether the change was made.';
        }
        renderAction(card, action, message);
        if (!message && (action.status === 'done' || action.status === 'undone')) {
            // The page behind the panel still shows the old version.
            const reload = document.createElement('button');
            reload.type = 'button';
            reload.className = 'btn btn-sm btn-link p-0';
            reload.textContent = 'Reload page to see it';
            reload.addEventListener('click', () => window.location.reload());
            card.querySelector('.chat-action-footer').appendChild(reload);
        }
    };

    const send = async text => {
        setBusy(true);
        addBubble('user').textContent = text;

        const bubble = addBubble('assistant');
        const body = document.createElement('div');
        const actions = document.createElement('div');
        const status = document.createElement('div');
        status.classList.add('chat-status', 'small');
        status.textContent = 'Thinking…';
        bubble.append(body, actions, status);
        scrollToBottom();

        let answer = '';
        let newParagraph = false;

        const handleEvent = event => {
            if (event.type === 'text') {
                if (newParagraph && answer) answer += '\n\n';
                newParagraph = false;
                answer += event.text;
                renderMarkdown(body, answer);
            } else if (event.type === 'status') {
                // Text before a tool call is a separate thought from the text after it.
                newParagraph = true;
                status.textContent = `${event.text}…`;
                return;
            } else if (event.type === 'action') {
                addAction(actions, event.action);
            } else if (event.type === 'error') {
                addError(bubble, event.text);
            }
            status.textContent = '';
            scrollToBottom();
        };

        try {
            // The page lets the assistant read "this meal" / "this week" as whatever is open.
            const res = await post(chatUrl, {message: text, page: {path: window.location.pathname}});
            if (!res.ok) {
                const data = await res.json().catch(() => ({}));
                handleEvent({type: 'error', text: data.message || 'Something went wrong. Please try again.'});
            } else {
                const reader = res.body.getReader();
                const decoder = new TextDecoder();
                let buffer = '';
                while (true) {
                    const {value, done} = await reader.read();
                    if (done) break;
                    buffer += decoder.decode(value, {stream: true});
                    const lines = buffer.split('\n');
                    buffer = lines.pop();
                    lines.filter(line => line.trim()).forEach(line => handleEvent(JSON.parse(line)));
                }
            }
        } catch (e) {
            handleEvent({type: 'error', text: 'Lost connection to the assistant. Please try again.'});
        }

        status.remove();
        setBusy(false);
        objs.input.focus();
    };

    objs.form.addEventListener('submit', event => {
        event.preventDefault();
        const text = objs.input.value.trim();
        if (!text || busy) return;
        objs.input.value = '';
        send(text);
    });

    objs.input.addEventListener('keydown', event => {
        if (event.key === 'Enter' && !event.shiftKey) {
            event.preventDefault();
            objs.form.requestSubmit();
        }
    });

    const load = async () => {
        loaded = true;
        setBusy(true);
        try {
            const res = await fetch(chatUrl, {headers: {Accept: 'application/json'}});
            if (!res.ok) throw new Error(res.statusText);
            const data = await res.json();
            if (data.messages.length) clearMessages();
            data.messages.forEach(message => {
                const bubble = addBubble(message.role);
                if (message.role === 'user') {
                    bubble.textContent = message.content;
                    return;
                }
                if (message.content) {
                    const body = document.createElement('div');
                    renderMarkdown(body, message.content);
                    bubble.appendChild(body);
                }
                if (message.actions && message.actions.length) {
                    const actions = document.createElement('div');
                    message.actions.forEach(action => addAction(actions, action));
                    bubble.appendChild(actions);
                }
                if (message.error) addError(bubble, message.error);
            });
            scrollToBottom();
        } catch (e) {
            loaded = false;  // try again next time the panel opens
        }
        setBusy(false);
    };

    objs.resetBtn.addEventListener('click', async () => {
        setBusy(true);
        await post(chatUrl, undefined, 'DELETE').catch(() => {});
        clearMessages();
        setBusy(false);
        objs.input.focus();
    });

    panel.addEventListener('show.bs.offcanvas', () => { if (!loaded) load(); });
    panel.addEventListener('shown.bs.offcanvas', () => objs.input.focus());
})();
