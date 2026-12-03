const days = document.getElementById("calendar-days");
const dialog = document.getElementById("calendar-entry-dialog");
const dateLabel = document.getElementById("calendar-entry-date");
const options = dialog.querySelectorAll(".calendar-entry-choices a");
let navigation;
let clickedDay;

if (typeof dialog.showModal === "function") {
    days.addEventListener("click", (event) => {
        const day = event.target.closest("a.day");
        if (!day || event.defaultPrevented || event.button !== 0 || event.detail === 0 ||
            event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;

        event.preventDefault();
        clearTimeout(navigation);
        if (event.detail > 1 && day === clickedDay) {
            clickedDay = null;
            const date = new URL(day.href).searchParams.get("dan");
            dateLabel.textContent = day.dataset.dateLabel;
            for (const option of options) {
                const url = new URL(option.href);
                url.searchParams.set("datum", date);
                option.href = url.href;
            }
            dialog.showModal();
            return;
        }

        // Wait for the second click before following the day link.
        clickedDay = day;
        navigation = setTimeout(() => window.location.assign(day.href), 500);
    });
}
