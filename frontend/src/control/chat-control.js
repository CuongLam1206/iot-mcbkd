(function () {
    const panel = document.getElementById('chatPanel');
    const launcher = document.getElementById('chatLauncher');
    const closeButton = document.getElementById('chatClose');
    const form = document.getElementById('chatForm');
    const input = document.getElementById('chatInput');
    const messages = document.getElementById('chatMessages');
    const status = document.getElementById('chatStatus');
    const alerts = document.getElementById('alertsList');
    if (!panel || !launcher || !form || !input || !messages || !status) return;

    const history = [];
    let dragState = null;
    let suppressNextClick = false;

    function setLauncherPosition(clientX, clientY, offsetX, offsetY) {
        const margin = 16;
        const rect = launcher.getBoundingClientRect();
        const maxLeft = Math.max(margin, window.innerWidth - rect.width - margin);
        const maxTop = Math.max(margin, window.innerHeight - rect.height - margin);
        const left = Math.min(Math.max(margin, clientX - offsetX), maxLeft);
        const top = Math.min(Math.max(margin, clientY - offsetY), maxTop);
        launcher.style.left = `${left}px`;
        launcher.style.top = `${top}px`;
        launcher.style.right = 'auto';
        launcher.style.bottom = 'auto';
    }

    launcher.addEventListener('pointerdown', event => {
        if (event.button !== 0 && event.pointerType !== 'touch') return;
        suppressNextClick = false;
        const rect = launcher.getBoundingClientRect();
        dragState = {
            pointerId: event.pointerId,
            startX: event.clientX,
            startY: event.clientY,
            offsetX: event.clientX - rect.left,
            offsetY: event.clientY - rect.top,
            moved: false
        };
        launcher.setPointerCapture?.(event.pointerId);
        launcher.classList.add('is-dragging');
    });
    launcher.addEventListener('pointermove', event => {
        if (!dragState || event.pointerId !== dragState.pointerId) return;
        if (Math.hypot(event.clientX - dragState.startX, event.clientY - dragState.startY) > 5) {
            dragState.moved = true;
            setLauncherPosition(event.clientX, event.clientY, dragState.offsetX, dragState.offsetY);
        }
    });
    launcher.addEventListener('pointerup', event => {
        if (!dragState || event.pointerId !== dragState.pointerId) return;
        suppressNextClick = dragState.moved;
        launcher.classList.remove('is-dragging');
        launcher.releasePointerCapture?.(event.pointerId);
        dragState = null;
    });
    launcher.addEventListener('pointercancel', () => {
        dragState = null;
        launcher.classList.remove('is-dragging');
    });
    window.addEventListener('resize', () => {
        if (!launcher.style.left) return;
        const rect = launcher.getBoundingClientRect();
        setLauncherPosition(rect.left + rect.width / 2, rect.top + rect.height / 2, rect.width / 2, rect.height / 2);
    });

    function setOpen(open) {
        panel.classList.toggle('is-open', open);
        panel.setAttribute('aria-hidden', String(!open));
        launcher.setAttribute('aria-expanded', String(open));
        if (open) input.focus();
        else launcher.focus();
    }
    launcher.addEventListener('click', () => {
        if (suppressNextClick) {
            suppressNextClick = false;
            return;
        }
        setOpen(!panel.classList.contains('is-open'));
    });
    closeButton?.addEventListener('click', () => setOpen(false));
    document.addEventListener('keydown', event => {
        if (event.key === 'Escape' && panel.classList.contains('is-open')) setOpen(false);
    });

    function addMessage(role, text) {
        const item = document.createElement('p');
        item.className = `chat-message ${role}`;
        item.textContent = text;
        messages.appendChild(item);
        messages.scrollTop = messages.scrollHeight;
    }
    async function readJson(response, fallback) {
        const contentType = response.headers.get('content-type') || '';
        if (!contentType.toLowerCase().includes('application/json')) {
            throw new Error(!response.ok ? `${fallback} (HTTP ${response.status})` : 'Máy chủ trả về dữ liệu không phải JSON.');
        }
        try { return await response.json(); }
        catch (_) { throw new Error(!response.ok ? `${fallback} (HTTP ${response.status})` : 'Phản hồi JSON không hợp lệ từ máy chủ.'); }
    }
    async function refreshAlerts() {
        if (!alerts) return;
        try {
            const response = await fetch('/api/v1/alerts');
            const data = await readJson(response, 'Không thể tải cảnh báo');
            if (!response.ok || data.status !== 'success') throw new Error(data.message || `Không thể tải cảnh báo (HTTP ${response.status})`);
            alerts.textContent = '';
            if (!Array.isArray(data.alerts) || !data.alerts.length) { alerts.textContent = 'Không có cảnh báo hiện tại.'; return; }
            data.alerts.forEach(alert => {
                const line = document.createElement('p');
                line.textContent = `${alert.sensor}: ${alert.status} (${alert.value})`;
                alerts.appendChild(line);
            });
        } catch (error) { alerts.textContent = error.message || 'Không thể tải cảnh báo.'; }
    }
    form.addEventListener('submit', async event => {
        event.preventDefault();
        const message = input.value.trim();
        if (!message || form.dataset.busy === 'true') return;
        addMessage('user', message);
        input.value = '';
        status.textContent = 'Đang xử lý...';
        form.dataset.busy = 'true';
        try {
            const led_names = {};
            for (let i = 1; i <= 4; i++) {
                const label = document.querySelector(`.led-control-grid .led${i} .led-name .sensor-name`);
                if (label && label.textContent.trim()) led_names[`LED${i}`] = label.textContent.trim();
            }
            const response = await fetch('/api/v1/chat', { method: 'POST', headers: { 'Content-Type': 'application/json', Accept: 'application/json' }, body: JSON.stringify({ message, history, led_names }) });
            const data = await readJson(response, 'Không thể gửi tin nhắn');
            if (!response.ok || data.status !== 'success') throw new Error(data.message || `Không thể gửi tin nhắn (HTTP ${response.status})`);
            if (typeof data.message !== 'string') throw new Error('Phản hồi không có nội dung hợp lệ.');
            addMessage('assistant', data.message);
            history.push({ role: 'user', content: message }, { role: 'assistant', content: data.message });
            while (history.length > 20) history.splice(0, 2);
            refreshAlerts();
        } catch (error) {
            addMessage('error', error.message || 'Không thể gửi tin nhắn.');
        } finally {
            status.textContent = '';
            form.dataset.busy = 'false';
        }
    });
    refreshAlerts();
    window.setInterval(refreshAlerts, 60000);
})();
