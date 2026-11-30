(() => {
    const create = document.querySelector('[data-experiment-create]');
    if (!create) return;

    const select = create.elements.video_id;
    const run = create.querySelector('[data-experiment-run]');
    const message = create.querySelector('[data-source-message]');
    const selected = create.querySelector('[data-source-selected]');
    const sourcePlayer = create.querySelector('[data-source-video]');
    const sourceToggle = create.querySelector('[data-preview-toggle]');
    const preview = document.getElementById(sourceToggle.getAttribute('aria-controls'));
    let sourceRequest;
    let sourceReady = false;
    let submitting = false;
    let durationEdited = false;
    const format = new Intl.NumberFormat(document.documentElement.lang, {maximumFractionDigits: 2});

    function showMessage(text) {
        message.textContent = text;
        message.hidden = !text;
    }

    async function loadSource() {
        sourceRequest?.abort();
        sourceReady = false;
        run.disabled = true;
        selected.hidden = true;
        preview.hidden = true;
        sourceToggle.setAttribute('aria-expanded', 'false');
        const previewMessage = sourcePlayer.nextElementSibling;
        previewMessage.hidden = true;
        delete sourcePlayer.dataset.compatible;
        sourcePlayer.removeAttribute('src');
        sourcePlayer.load();
        const option = select.selectedOptions[0];
        showMessage(option?.dataset.reason || '');
        if (!option?.dataset.source || option.dataset.reason) return;

        const request = new AbortController();
        sourceRequest = request;
        showMessage(create.dataset.checking);
        try {
            const response = await fetch(option.dataset.source, {signal: request.signal});
            if (response.redirected || !response.ok) throw new Error();
            const source = await response.json();
            if (request.signal.aborted) return;
            showMessage(source.reason || '');
            if (source.reason) return;

            option.dataset.duration = source.duration;
            create.querySelector('[data-source-title]').textContent = source.title;
            create.querySelector('[data-source-owner]').textContent = '@' + source.owner;
            create.querySelector('[data-source-date]').textContent = source.uploaded;
            create.querySelector('[data-source-duration-label]').textContent = source.duration_label;
            create.querySelector('[data-source-thumbnail]').src = source.thumbnail;
            create.querySelector('[data-source-link]').href = source.preview;
            sourcePlayer.dataset.url = source.preview;
            sourcePlayer.dataset.compatible = source.compatible_preview;
            selected.hidden = false;
            if (!durationEdited) {
                create.elements.target_minutes.value = 0;
                create.elements.target_seconds.value = Math.min(30, Math.ceil(source.duration) - 1);
            }
            create.querySelector('.duration-control').dispatchEvent(new Event('input'));
            sourceReady = true;
            run.disabled = submitting;
        } catch (error) {
            if (!request.signal.aborted) showMessage(create.dataset.checkFailed);
        }
    }

    select.addEventListener('change', loadSource);
    create.querySelector('.duration-control').addEventListener('input', event => {
        if (event.isTrusted) durationEdited = true;
    });
    create.querySelectorAll('[data-preset]').forEach(button => {
        button.addEventListener('click', () => { durationEdited = true; });
    });
    sourceToggle.addEventListener('click', () => {
        preview.hidden = !preview.hidden;
        sourceToggle.setAttribute('aria-expanded', String(!preview.hidden));
        if (preview.hidden) sourcePlayer.pause();
        else if (!sourcePlayer.hasAttribute('src')) sourcePlayer.src = sourcePlayer.dataset.url;
    });
    create.addEventListener('submit', event => {
        if (!sourceReady || submitting) {
            event.preventDefault();
            return;
        }
        submitting = true;
        run.disabled = true;
        run.textContent = run.dataset.submitting;
    });
    const runLabel = run.textContent;
    window.addEventListener('pageshow', () => {
        submitting = false;
        run.textContent = runLabel;
        loadSource();
    });

    const page = document.querySelector('.experiment-page');
    for (const player of page.querySelectorAll('[data-preview-player]')) {
        const note = player.nextElementSibling;
        player.addEventListener('loadedmetadata', () => { note.hidden = true; });
        player.addEventListener('error', () => {
            if (!player.hasAttribute('src')) return;
            const compatible = player.dataset.compatible;
            if (compatible && player.getAttribute('src') !== compatible) {
                note.textContent = page.dataset.previewPreparing;
                player.src = compatible;
                player.load();
            } else {
                note.textContent = page.dataset.previewFailed;
            }
            note.hidden = false;
        });
    }

    const quality = document.querySelector('[data-quality]');
    if (quality) {
        const intervals = quality.querySelector('[data-intervals]');
        const template = quality.querySelector('[data-interval-template]');
        const player = quality.querySelector('[data-reference-video]');
        const add = quality.querySelector('[data-add-interval]');
        const updateAdd = () => { add.disabled = intervals.children.length >= 100; };
        const updateCapture = () => {
            const ready = player && Number.isFinite(player.duration);
            intervals.querySelectorAll('[data-capture]').forEach(button => { button.disabled = !ready; });
        };
        player?.addEventListener('loadedmetadata', updateCapture);
        player?.addEventListener('emptied', updateCapture);
        const dialog = quality.closest('dialog');
        const detailsLink = document.querySelector('[data-open-quality]');
        detailsLink?.addEventListener('click', event => {
            if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
            event.preventDefault();
            if (dialog) {
                dialog.showModal();
            } else {
                quality.open = true;
                quality.scrollIntoView();
                quality.querySelector('summary').focus({preventScroll: true});
            }
        });
        dialog?.addEventListener('close', () => {
            player?.pause();
            detailsLink?.focus({preventScroll: true});
        });
        if (dialog?.hasAttribute('data-auto-open')) dialog.showModal();
        add.addEventListener('click', () => {
            intervals.append(template.content.cloneNode(true));
            updateCapture();
            intervals.lastElementChild.querySelector('input').focus();
            updateAdd();
        });
        intervals.addEventListener('click', event => {
            const button = event.target.closest('button');
            if (!button) return;
            const row = button.closest('[data-interval]');
            if (button.hasAttribute('data-remove-interval')) {
                row.remove();
                updateAdd();
                (intervals.lastElementChild?.querySelector('input') || add).focus();
            } else if (button.dataset.capture && player && Number.isFinite(player.duration)) {
                const milliseconds = Math.floor(player.currentTime * 1000);
                const seconds = ((milliseconds % 60000) / 1000).toFixed(3).padStart(6, '0');
                row.querySelector('[name="' + button.dataset.capture + '"]').value =
                    String(Math.floor(milliseconds / 60000)).padStart(2, '0') + ':' + seconds;
            }
        });
        updateAdd();
        updateCapture();
    }

    const charts = document.getElementById('experiment-charts');
    if (!charts) return;

    const svgNS = 'http://www.w3.org/2000/svg';
    const percent = new Intl.NumberFormat(document.documentElement.lang, {
        style: 'percent', minimumFractionDigits: 2, maximumFractionDigits: 2
    });
    const shortNames = document.documentElement.lang === 'en'
        ? {visual: 'Visual', audio: 'Audio', text: 'Language', fusion: 'Fixed', adaptive: 'Adaptive'}
        : {visual: 'Hình ảnh', audio: 'Âm thanh', text: 'Ngôn ngữ', fusion: 'Cố định', adaptive: 'Thích ứng'};

    function svgElement(parent, tag, attributes, text) {
        const element = document.createElementNS(svgNS, tag);
        Object.entries(attributes).forEach(([key, value]) => element.setAttribute(key, value));
        if (text !== undefined) element.textContent = text;
        parent.append(element);
        return element;
    }

    function drawChart(container, rows) {
        const key = container.dataset.chart;
        const temporal = key === 'temporal';
        const score = temporal || key === 'rouge1';
        const series = temporal ? ['precision', 'recall', 'f1'] : [key];
        const seriesLabels = {precision: 'Precision', recall: 'Recall', f1: 'F1', rouge1: 'ROUGE-1 F1'};
        const values = rows.map(row => series.map(metric => temporal ? row.temporal?.[metric] : row[metric]));
        const present = values.flat().filter(Number.isFinite);
        container.replaceChildren();
        if (!present.length) {
            const note = document.createElement('p');
            note.className = 'muted';
            note.textContent = temporal ? charts.dataset.noTemporal :
                key === 'rouge1' ? charts.dataset.noRouge : charts.dataset.noData;
            container.append(note);
            return;
        }

        const target = key === 'output_duration' ? Number(charts.dataset.target) : null;
        const upper = score ? 1 : Math.max(1, ...present, target || 0) * 1.12;
        const display = value => score ? percent.format(value) : format.format(value);
        const unit = score ? '' : ' ' + charts.dataset.seconds;
        const left = 48, right = 405, top = 17, base = 147;
        const y = value => base - (base - top) * value / upper;
        const svg = svgElement(container, 'svg', {viewBox: '0 0 416 178', role: 'group',
            'aria-labelledby': container.getAttribute('aria-labelledby')});
        for (let step = 0; step <= 4; step++) {
            const value = upper * step / 4;
            svgElement(svg, 'line', {x1: left, x2: right, y1: y(value), y2: y(value), class: 'experiment-gridline'});
            svgElement(svg, 'text', {x: left - 6, y: y(value) + 4, 'text-anchor': 'end'},
                score ? Math.round(value * 100) + '%' : display(value));
        }
        const details = document.createElement('output');
        details.className = 'experiment-chart-value';
        details.setAttribute('aria-live', 'polite');
        const band = (right - left) / rows.length;
        rows.forEach((row, index) => {
            const center = left + band * (index + 0.5);
            svgElement(svg, 'text', {x: center, y: 169, 'text-anchor': 'middle'}, shortNames[row.mode] || row.mode);
            const width = temporal ? 13 : 36;
            const group = svgElement(svg, 'g', {'data-mode': row.mode});
            values[index].forEach((value, position) => {
                const x = center + (position - (series.length - 1) / 2) * (width + 6);
                if (!Number.isFinite(value)) {
                    svgElement(group, 'text', {x, y: base - 4, 'text-anchor': 'middle'}, '—');
                    return;
                }
                const label = row.name + ' · ' + (seriesLabels[series[position]] ? seriesLabels[series[position]] + ' · ' : '') + display(value) + unit;
                const bar = svgElement(group, 'rect', {x: x - width / 2, y: y(value) - (value === 0 ? 2 : 0),
                    width, height: Math.max(2, base - y(value)), class: 'experiment-bar',
                    'fill-opacity': [1, 0.65, 0.38][position], tabindex: 0, role: 'img', 'aria-label': label});
                svgElement(bar, 'title', {}, label);
                for (const event of ['pointerenter', 'focus', 'click']) {
                    bar.addEventListener(event, () => { details.textContent = label; });
                }
                if (!temporal) svgElement(group, 'text', {x, y: y(value) - 5, 'text-anchor': 'middle'}, display(value));
            });
        });
        if (target !== null) {
            const line = svgElement(svg, 'line', {x1: left, x2: right, y1: y(target), y2: y(target), class: 'experiment-target'});
            svgElement(line, 'title', {}, charts.dataset.targetLabel + ' · ' + format.format(target) + unit);
        }
        if (temporal || target !== null) {
            const legend = document.createElement('p');
            legend.className = 'experiment-chart-legend';
            if (temporal) {
                series.forEach((item, index) => {
                    const label = document.createElement('span');
                    label.className = 'experiment-series experiment-series-' + index;
                    label.textContent = seriesLabels[item];
                    legend.append(label);
                });
            } else {
                legend.classList.add('experiment-target-key');
                legend.textContent = charts.dataset.targetLabel + ' · ' + format.format(target) + unit;
            }
            container.append(legend);
        }
        container.append(details);
        if (values.flat().some(value => !Number.isFinite(value))) {
            const note = document.createElement('small');
            note.className = 'muted';
            note.textContent = charts.dataset.partial;
            container.append(note);
        }
    }

    const chartContainers = charts.querySelectorAll('[data-chart]');
    const pollError = document.querySelector('[data-poll-error]');
    const completed = document.querySelector('[data-completed]');
    const empty = document.querySelector('[data-compare-empty]');
    const active = row => ['running', 'queued'].includes(row.state);
    const number = value => Number.isFinite(value) ? format.format(value) : '—';
    const rowNodes = new Map(Array.from(document.querySelectorAll('[data-job]'), row => [row.dataset.job, row]));
    const scoreRows = new Map(Array.from(charts.querySelectorAll('[data-score-job]'), row => [row.dataset.scoreJob, row]));
    let signature;
    let previousRows = new Map();

    function update(rows) {
        completed.textContent = rows.filter(row => row.state === 'done').length;
        empty.hidden = rows.some(row => row.output);
        for (const row of rows) {
            const scoreRow = scoreRows.get(row.id);
            if (!scoreRow) continue;
            for (const cell of scoreRow.querySelectorAll('[data-score]')) {
                const key = cell.dataset.score;
                const value = key === 'rouge1' ? row.rouge1 : row.temporal?.[key];
                cell.textContent = Number.isFinite(value) ? percent.format(value) : '—';
            }
            for (const note of scoreRow.querySelectorAll('[data-score-issue]')) {
                const issue = row.score_issues?.[note.dataset.scoreIssue === 'f1' ? 'temporal' : 'rouge1'];
                note.textContent = issue || '';
                note.hidden = !issue;
            }
            const element = rowNodes.get(row.id);
            if (!element) continue;
            const state = element.querySelector('[data-state]');
            state.className = 'badge ' + row.state;
            state.textContent = row.status;
            const stage = element.querySelector('[data-stage]');
            stage.hidden = row.state !== 'running';
            stage.textContent = row.stage;
            const queue = element.querySelector('[data-queue]');
            if (queue) {
                queue.hidden = !row.queue_status;
                queue.textContent = row.queue_status || '';
            }
            const progress = element.querySelector('progress');
            progress.value = row.progress;
            progress.hidden = !active(row);
            const percentage = element.querySelector('[data-progress]');
            percentage.textContent = row.progress + '%';
            percentage.hidden = !active(row);
            const error = element.querySelector('[data-error]');
            error.hidden = !row.error;
            error.textContent = row.error || '';
            element.querySelector('[data-elapsed]').textContent = number(row.elapsed);
            element.querySelector('[data-output-seconds]').textContent = number(row.output_duration);
            const retry = element.querySelector('[data-retry]');
            retry.hidden = !row.retry;
            if (row.retry) retry.action = row.retry;
            element.querySelector('[data-result]').hidden = !row.output;
            element.querySelector('[data-no-output]').hidden = row.state !== 'done' || !!row.output;
            const card = document.getElementById('output-' + row.id);
            card.hidden = !row.output;
            const player = card.querySelector('video');
            if (row.output && player.getAttribute('src') !== row.output) player.src = row.output;
            if (!row.output && previousRows.get(row.id)?.output) {
                player.removeAttribute('src');
                player.load();
            }
        }
        previousRows = new Map(rows.map(row => [row.id, row]));
        const current = JSON.stringify(rows.map(row => [row.id, row.elapsed, row.output_duration, row.temporal, row.rouge1]));
        if (current !== signature) {
            chartContainers.forEach(container => drawChart(container, rows));
            signature = current;
        }
    }

    const evaluationPanel = document.getElementById('experiment-quality');
    const referenceEditor = evaluationPanel.querySelector('[data-reference-editor]');
    const referencePlayer = evaluationPanel.querySelector('[data-reference-video]');
    const field = name => evaluationPanel.querySelector('[data-' + name + ']') || charts.querySelector('[data-' + name + ']');
    let evaluating = false;
    let displayedReference;
    let clipEnd;
    referencePlayer?.addEventListener('timeupdate', () => {
        if (clipEnd !== undefined && referencePlayer.currentTime >= clipEnd) {
            referencePlayer.pause();
            clipEnd = undefined;
        }
    });

    function clock(seconds) {
        const length = Math.round(seconds * 1e6);
        const minutes = String(Math.floor(length / 60000000)).padStart(2, '0');
        const remainder = ((length % 60000000) / 1e6).toFixed(6).padStart(9, '0').replace(/(\.\d*?[1-9])0+$|\.0+$/, '');
        return minutes + ':' + remainder;
    }

    function updateEvaluation(task, reference) {
        evaluating = task.active;
        field('evaluation-status').textContent = task.label || '';
        field('evaluation-status').hidden = !task.active && task.state !== 'failed';
        field('evaluation-reason').textContent = task.reason || '';
        field('evaluation-reason').hidden = !task.reason;
        const timings = [];
        for (const [value, label] of [[task.reference_seconds, evaluationPanel.dataset.referenceTimeLabel],
                                     [task.scoring_seconds, evaluationPanel.dataset.scoreTimeLabel]]) {
            if (Number.isFinite(value)) timings.push(label + ' · ' + format.format(value) + ' ' + charts.dataset.seconds);
        }
        field('evaluation-timing').textContent = timings.join(' / ');
        field('evaluation-timing').hidden = !timings.length;
        field('evaluation-action').elements.revision.value = task.revision || '';
        field('evaluation-action').hidden = !['idle', 'failed'].includes(task.state);
        if (task.state === 'failed') {
            field('evaluation-action').querySelector('button').textContent = evaluationPanel.dataset.retryLabel;
        }
        const signature = JSON.stringify(reference);
        if (signature === displayedReference) return;
        const first = displayedReference === undefined;
        displayedReference = signature;
        field('reference-ai').hidden = reference.provenance !== 'ai' || !!reference.checked;
        charts.querySelector('[data-score-provenance]').hidden = field('reference-ai').hidden;
        const popup = document.getElementById('ai-reference-info');
        if (field('reference-ai').hidden && popup?.matches(':popover-open')) popup.hidePopover();
        field('reference-verified').hidden = !reference.checked;
        field('reference-assisted').hidden = !reference.generator;
        field('reference-missing').hidden = !!(reference.intervals.length || reference.text);
        const generator = reference.generator;
        const input = generator?.input === 'timestamped_transcript' ? evaluationPanel.dataset.transcriptLabel
            : generator?.input === 'timestamped_sampled_frame_descriptions' ? evaluationPanel.dataset.framesLabel : '';
        field('reference-meta').textContent = [reference.version && evaluationPanel.dataset.versionLabel + ' ' + reference.version,
            reference.language, generator?.config?.model, input].filter(Boolean).join(' · ');
        field('reference-overview').textContent = reference.overview || '';
        field('reference-text').textContent = reference.text;
        const list = field('reference-intervals');
        list.replaceChildren();
        for (const [start, end] of reference.intervals) {
            const part = reference.details?.find(item => item.start === start && item.end === end);
            const item = document.createElement('li');
            const label = clock(start) + ' – ' + clock(end);
            if (referencePlayer) {
                const button = document.createElement('button');
                button.type = 'button';
                button.className = 'outline small';
                button.textContent = label;
                button.addEventListener('click', () => {
                    const seek = () => {
                        referencePlayer.currentTime = start;
                        clipEnd = end;
                        referencePlayer.play().catch(() => {});
                    };
                    if (referencePlayer.readyState) seek();
                    else {
                        referencePlayer.addEventListener('loadedmetadata', seek, {once: true});
                        referencePlayer.load();
                    }
                });
                item.append(button);
            } else item.append(label + ' ');
            if (part?.content) item.append(part.content + ' · ' + part.reason);
            list.append(item);
        }
        if (!first && !referenceEditor.open) {
            const inputs = field('intervals');
            const template = field('interval-template');
            inputs.replaceChildren();
            for (const [start, end] of reference.intervals.length ? reference.intervals : [['', '']]) {
                const copy = template.content.cloneNode(true);
                copy.querySelector('[name=start]').value = start === '' ? '' : clock(start);
                copy.querySelector('[name=end]').value = end === '' ? '' : clock(end);
                copy.querySelectorAll('[data-capture]').forEach(button => {
                    button.disabled = !Number.isFinite(referencePlayer?.duration);
                });
                inputs.append(copy);
            }
            field('add-interval').disabled = inputs.children.length >= 100;
            referenceEditor.querySelector('[name=reference_text]').value = reference.text;
        }
    }
    function schedule() {
        if (evaluating || Array.from(previousRows.values()).some(active)) setTimeout(poll, 3000);
    }

    async function poll() {
        try {
            const response = await fetch(charts.dataset.statusUrl);
            if (!response.ok || response.redirected) throw new Error();
            const data = await response.json();
            update(data.rows);
            updateEvaluation(data.evaluation, data.reference);
            pollError.hidden = true;
        } catch {
            pollError.hidden = false;
        }
        schedule();
    }

    const initial = document.getElementById('experiment-data').dataset;
    update(JSON.parse(initial.rows));
    updateEvaluation(JSON.parse(initial.evaluation), JSON.parse(initial.reference));
    schedule();
})();
