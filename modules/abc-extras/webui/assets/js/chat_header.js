/*
 * abc-extras -- live height tracking for the chat header shell.
 *
 * core's init.js still runs the same observer while its header block exists;
 * both write the same value, so the only visible effect is that
 * --header-height keeps working if upstream deletes that block along with
 * templates/chat/header.html. #messages' reserved top padding, the pinned
 * prompt's stick offset and chat.js's headerInset() all read the variable.
 *
 * no header (setting off) => no observer, and the variable keeps its 0px
 * fallback, which is exactly the current layout.
 */
(function trackAbcExtrasHeader() {
    const header = document.getElementById("ae-chat-header");
    if (!header) return;

    const pushHeight = () => {
        const height = header.offsetHeight;
        document.documentElement.style.setProperty("--header-height", `${height}px`);
        // releases the header's min-height once its content is gone
        document.body.classList.toggle("header-empty", height === 0);
    };

    pushHeight();
    new ResizeObserver(pushHeight).observe(header);
})();
