const resend = document.querySelector('[data-reset-wait]');
const counter = resend?.querySelector('span');

if (counter) {
    const deadline = Date.now() + Number(resend.dataset.resetWait) * 1000;
    resend.disabled = true;
    const timer = setInterval(() => {
        const seconds = Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
        counter.textContent = seconds;
        if (seconds === 0) {
            clearInterval(timer);
            resend.textContent = resend.textContent.replace(/ \(0s\)$/, '');
            resend.disabled = false;
        }
    }, 250);
}
