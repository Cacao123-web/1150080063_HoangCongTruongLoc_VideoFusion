'use strict';
document.querySelectorAll('[data-confirm]').forEach(form=>form.addEventListener('submit',e=>{if(!confirm(form.dataset.confirm)) e.preventDefault();}));
const radios=document.querySelectorAll('input[name=source]');
function sourceChange(){const selected=document.querySelector('input[name=source]:checked')?.value;document.querySelectorAll('[data-source-panel]').forEach(p=>{p.hidden=p.dataset.sourcePanel!==selected;p.querySelectorAll('input').forEach(i=>{i.disabled=p.hidden;i.required=!p.hidden;});});}
radios.forEach(r=>r.addEventListener('change',sourceChange));if(radios.length) sourceChange();
document.getElementById('clear-file')?.addEventListener('click',()=>{document.querySelector('input[name=video]').value='';});
document.getElementById('upload-form')?.addEventListener('submit',()=>{document.getElementById('submit-upload').disabled=true;document.getElementById('upload-notice').hidden=false;});
const panel=document.getElementById('processing');
if (panel) {
    const en = document.documentElement.lang === 'en';
    let failures = 0;
    let timer;
    let polling = false;
    async function poll() {
        if (polling || document.hidden) return;
        polling = true;
        try {
            const response = await fetch(`/jobs/${panel.dataset.job}/status`);
            if (response.redirected) {
                location.href = response.url;
                return;
            }
            if (response.status === 404) {
                location.reload();
                return;
            }
            if (!response.ok) throw new Error();
            const data = await response.json();
            if (!['queued', 'running'].includes(data.state)) {
                location.reload();
                return;
            }
            const parts = data.total_parts == null ? '' : ' · ' + data.completed_parts + '/' + data.total_parts;
            document.getElementById('stage').textContent = data.stage + parts;
            const elapsed = document.getElementById('elapsed');
            const waiting = data.state === 'queued';
            elapsed.textContent = waiting
                ? (en ? 'Waiting time ' : 'Thời gian chờ ') + Math.floor(data.waiting_seconds) + ' s'
                : (en ? 'Processing time ' : 'Thời gian xử lý ') + data.elapsed + ' s';
            if (data.updated_at) {
                elapsed.textContent += ' · ' + (en ? 'Last update ' : 'Cập nhật ') +
                    new Date(data.updated_at).toLocaleTimeString(en ? 'en-GB' : 'vi-VN', {timeZone:'Asia/Bangkok'});
            }
            const position = waiting && data.queue_position
                ? ' · ' + (en ? 'Queue position ' : 'Vị trí hàng đợi ') + data.queue_position
                : '';
            document.getElementById('queue-position').textContent = data.cancel_requested
                ? (en ? 'Cancellation requested…' : 'Đang yêu cầu dừng…')
                : (data.queue_message || '') + position;
            failures = 0;
        } catch {
            if (++failures >= 3) document.getElementById('queue-position').textContent =
                en ? 'Connection interrupted. Retrying…' : 'Mất kết nối. Đang thử lại…';
        } finally {
            polling = false;
        }
        timer = setTimeout(poll, 4000);
    }
    document.addEventListener('visibilitychange', () => {
        clearTimeout(timer);
        if (!document.hidden) poll();
    });
    timer = setTimeout(poll, 1000);
}

const editor = document.getElementById('story-editor');
if (editor) {
    const en = document.documentElement.lang === 'en';
    const label = (vi, english) => en ? english : vi;
    const status = document.getElementById('draft-status');
    const revision = editor.elements.revision;
    let changed = 0;
    let saved = revision.value === '0' && !status.dataset.saved ? -1 : 0;
    let timer;
    let pending;
    let conflict = false;
    let submitting = false;
    const showSaved = value => {
        const time = new Date(value).toLocaleTimeString(en ? 'en-GB' : 'vi-VN', {timeZone: 'Asia/Bangkok'});
        status.textContent = label('Đã lưu lúc ', 'Saved at ') + time;
    };
    if (editor.dataset.save) {
        if (status.dataset.saved) showSaved(status.dataset.saved);
        function save() {
            if (pending) return pending;
            if (conflict) return Promise.resolve(false);
            const generation = changed;
            status.textContent = label('Đang lưu…', 'Saving…');
            pending = (async () => {
                try {
                    const response = await fetch(editor.dataset.save, {
                        method: 'POST', body: new FormData(editor), signal: AbortSignal.timeout(15000)
                    });
                    if (response.status === 409) {
                        conflict = true;
                        status.textContent = label(
                            'Bản nháp đã thay đổi ở tab khác. Hãy sao chép phần đang sửa trước khi tải lại.',
                            'The draft changed in another tab. Copy your edits before reloading.');
                        return false;
                    }
                    if (!response.ok || response.redirected) throw new Error();
                    const data = await response.json();
                    revision.value = data.revision;
                    const languageRevision = editor.closest('main').querySelector('form[action$="/story-language"] [name=revision]');
                    if (languageRevision) languageRevision.value = data.revision;
                    saved = generation;
                    showSaved(data.saved_at);
                    return true;
                } catch {
                    status.textContent = label('Lưu thất bại. Hãy thử lại.', 'Save failed. Try again.');
                    return false;
                } finally {
                    pending = null;
                    if (!conflict && changed > generation && !submitting) {
                        clearTimeout(timer);
                        timer = setTimeout(save, 850);
                    }
                }
            })();
            return pending;
        }
        editor.addEventListener('input', () => {
            changed++;
            clearTimeout(timer);
            if (!submitting) timer = setTimeout(save, 850);
        });
        document.getElementById('save-draft').addEventListener('click', () => {
            clearTimeout(timer);
            save();
        });
        window.addEventListener('beforeunload', event => {
            if (!submitting && changed > 0 && changed !== saved) {
                event.preventDefault();
                event.returnValue = '';
            }
        });
        editor.addEventListener('submit', async event => {
            event.preventDefault();
            if (submitting) return;
            submitting = true;
            clearTimeout(timer);
            if (pending && !await pending) {
                submitting = false;
                return;
            }
            while (saved !== changed) {
                if (!await save()) {
                    submitting = false;
                    return;
                }
            }
            HTMLFormElement.prototype.submit.call(editor);
        });
    }
    const player = document.getElementById('source-player');
    let stopAt = null;
    const shot = document.getElementById('scene-thumbnail');
    let capture = false;
    player.addEventListener('seeked', () => {
        if (!capture || !player.videoWidth) return;
        capture = false;
        shot.width = 320;
        shot.height = Math.round(320 * player.videoHeight / player.videoWidth);
        shot.getContext('2d').drawImage(player, 0, 0, shot.width, shot.height);
        shot.hidden = false;
    });
    player.addEventListener('timeupdate', () => {
        if (stopAt !== null && player.currentTime >= stopAt) {
            player.pause();
            stopAt = null;
        }
    });
    editor.addEventListener('click', event => {
        const button = event.target.closest('button[data-start]');
        if (!button || player.readyState < 1) return;
        capture = true;
        player.currentTime = Number(button.dataset.start);
        stopAt = Number(button.dataset.end);
        player.play().catch(() => {});
    });
    const paragraphs = [...editor.querySelectorAll('[data-paragraph]')];
    function refreshRanges() {
        const all = [];
        for (const paragraph of paragraphs) {
            const field = paragraph.querySelector('[data-ranges]');
            const preview = paragraph.querySelector('[data-range-preview]');
            const output = paragraph.querySelector('[data-range-duration]');
            let duration = 0;
            let invalid = false;
            preview.replaceChildren();
            for (const line of field.value.trim().split('\n').filter(Boolean)) {
                const parts = line.split(',');
                const [start, end] = parts.map(Number);
                if (parts.length !== 2 || parts.some(part => !part.trim()) ||
                    !Number.isFinite(start) || !Number.isFinite(end) || start < 0 || end - start < .04 - 1e-8 ||
                    (Number.isFinite(player.duration) && end > player.duration)) {
                    invalid = true;
                    continue;
                }
                duration += end - start;
                all.push({start, end, output});
                const button = document.createElement('button');
                button.type = 'button';
                button.className = 'outline';
                button.dataset.start = start;
                button.dataset.end = end;
                button.textContent = '▶ ' + start + '–' + end + ' s';
                preview.append(button);
            }
            const voice = Number(paragraph.dataset.voice);
            output.textContent = invalid ? label('Có khoảng cảnh không hợp lệ.', 'A scene range is invalid.') :
                duration ? label('Thời lượng cảnh: ', 'Scene duration: ') + duration.toFixed(1) + ' s' : '';
            const narration = paragraph.querySelector('[name=scripts]');
            if (voice && narration.value === narration.defaultValue) {
                output.textContent += (output.textContent ? ' · ' : '') + label('Giọng kể: ', 'Narration: ') + voice.toFixed(1) + ' s';
                if (duration && duration + .04 < voice) output.textContent += label(' · Cảnh ngắn hơn lời kể.', ' · Scenes are shorter than narration.');
            } else if (duration && narration.value.trim()) {
                const pace = editor.dataset.language === 'vi' ? 2.6 : 2;
                const estimated = narration.value.trim().split(/\s+/).length / pace;
                if (duration < estimated) output.textContent += label(' · Cảnh có thể ngắn hơn lời kể.', ' · Scenes may be shorter than narration.');
            }
        }
        const repeated = new Set();
        all.forEach((range, i) => {
            for (const other of all.slice(i + 1)) {
                if (range.start < other.end && other.start < range.end) {
                    repeated.add(range.output);
                    repeated.add(other.output);
                }
            }
        });
        repeated.forEach(output => output.textContent += label(' · Có cảnh trùng.', ' · Ranges overlap.'));
    }
    for (const section of paragraphs) {
        section.querySelector('[name=scripts]').addEventListener('input', () => {
            section.querySelector('[data-review]').hidden = section.querySelector('[name=scripts]').value === section.dataset.original;
            refreshRanges();
        });
        section.querySelector('[data-ranges]').addEventListener('input', refreshRanges);
    }
    player.addEventListener('loadedmetadata', refreshRanges);
    refreshRanges();

    const caption = editor.querySelector('[data-caption-preview]');
    function styleCaption() {
        caption.dataset.size = editor.elements.size.value;
        caption.dataset.color = editor.elements.color.value;
        caption.dataset.background = editor.elements.background.value;
        caption.dataset.position = editor.elements.position.value;
    }
    editor.addEventListener('change', styleCaption);
    styleCaption();
}

const fileInput = document.querySelector('input[name=video]');
if (fileInput) {
    const preview = document.getElementById('file-preview');
    let previewUrl;
    const updateFile = () => {
        if (previewUrl) URL.revokeObjectURL(previewUrl);
        preview.removeAttribute('src');
        preview.hidden = true;
        const file = fileInput.files[0];
        document.getElementById('file-details').textContent = file ?
            file.name + ' · ' + (file.size / 1048576).toFixed(1) + ' MiB' : '';
        if (file) {
            previewUrl = URL.createObjectURL(file);
            preview.src = previewUrl;
        }
    };
    preview.addEventListener('loadedmetadata', () => { preview.hidden = false; });
    preview.addEventListener('error', () => { preview.hidden = true; });
    fileInput.addEventListener('change', updateFile);
    document.getElementById('clear-file').addEventListener('click', updateFile);
}

document.querySelectorAll('.duration-control').forEach(control => {
    const form = control.closest('form');
    const minutes = form.elements.target_minutes;
    const seconds = form.elements.target_seconds;
    const preview = form.querySelector('#file-preview');
    const video = form.elements.video_id;
    const presets = control.querySelectorAll('[data-preset]');
    const maximum = Number(control.dataset.max);
    const format = total => [Math.floor(total / 60), Math.floor(total % 60)]
        .map(part => String(part).padStart(2, '0')).join(':');

    function refresh() {
        const selected = form.querySelector('input[name=source]:checked')?.value;
        const rawSource = video ? video.selectedOptions[0]?.dataset.duration : control.dataset.sourceDuration;
        const source = selected === 'upload' && fileInput.files.length && preview.hasAttribute('src')
            ? preview.duration : Number(rawSource);
        const known = Number.isFinite(source) && source > 0;
        const limit = known ? Math.min(maximum, Math.ceil(source) - 1) : maximum;
        const total = Number(minutes.value) * 60 + Number(seconds.value);
        const whole = /^[0-9]+$/.test(minutes.value) && /^[0-9]+$/.test(seconds.value);
        const invalid = !whole || Number(seconds.value) > 59 || total <= 0;
        const error = invalid ? control.dataset.invalid : total > limit ? control.dataset.overLimit : '';
        seconds.setCustomValidity(error);
        control.querySelector('[data-duration-error]').textContent = error;
        control.querySelector('[data-original]').value = known ? format(source) : control.dataset.unknown;
        control.querySelector('[data-desired]').value = invalid ? '—' : format(total);
        control.querySelector('[data-limit]').value = format(limit);
        const note = control.querySelector('[data-deferred-note]');
        note.hidden = known || (selected !== 'youtube' && control.dataset.youtubeSource !== 'true');
        note.textContent = note.hidden ? '' : control.dataset.deferred;
        presets.forEach(button => { button.disabled = Number(button.dataset.preset) > limit; });
    }

    presets.forEach(button => button.addEventListener('click', () => {
        const preset = Number(button.dataset.preset);
        minutes.value = Math.floor(preset / 60);
        seconds.value = preset % 60;
        refresh();
    }));
    control.addEventListener('input', refresh);
    form.addEventListener('change', refresh);
    preview?.addEventListener('loadedmetadata', refresh);
    preview?.addEventListener('emptied', refresh);
    form.querySelector('#clear-file')?.addEventListener('click', refresh);
    refresh();
});
