const days = document.getElementById("calendar-days");
const dialog = document.getElementById("calendar-entry-dialog");
const detailsDate = document.getElementById("calendar-details-date");
const dialogDate = document.getElementById("calendar-entry-date");
const records = document.getElementById("calendar-day-records");
const filterDate = document.getElementById("calendar-filter-date");
const emptyDay = document.getElementById("calendar-empty-day").content;
const dateLinks = document.querySelectorAll("a[data-calendar-date-param]");
const visibleDays = new Map(Array.from(days.querySelectorAll("a.day"), day => [day.dataset.calendarSelect, day]));
const recordTemplates = new Map(Array.from(document.querySelectorAll("template[data-day-records]"),
    template => [template.dataset.dayRecords, template.content]));
const initialDay = days.querySelector('[aria-current="date"]');
const initialRecords = document.createDocumentFragment();
initialRecords.append(...records.cloneNode(true).childNodes);
recordTemplates.set(initialDay.dataset.calendarSelect, initialRecords);
let selectedDay = initialDay;

function plainClick(event) {
    return !event.defaultPrevented && event.button === 0 &&
        !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey;
}

function showDay(day) {
    if (day === selectedDay) return;

    selectedDay.classList.remove("selected");
    selectedDay.removeAttribute("aria-current");
    day.classList.add("selected");
    day.setAttribute("aria-current", "date");
    selectedDay = day;

    const { calendarSelect: date, dateLabel } = day.dataset;
    detailsDate.textContent = dateLabel;
    dialogDate.textContent = dateLabel;
    filterDate.value = date;
    records.replaceChildren((recordTemplates.get(date) || emptyDay).cloneNode(true));

    for (const link of dateLinks) {
        const url = new URL(link.href);
        const param = link.dataset.calendarDateParam;
        url.searchParams.set(param, param === "year" ? date.slice(0, 4) : date);
        link.href = url.href;
    }
}

document.addEventListener("click", (event) => {
    const link = event.target.closest("a[data-calendar-select]");
    if (!link || !plainClick(event)) return;

    const day = visibleDays.get(link.dataset.calendarSelect);
    if (!day) return;

    event.preventDefault();
    if (day !== selectedDay) {
        window.history.pushState(null, "", day.href);
        showDay(day);
    }
});

window.addEventListener("popstate", () => {
    const date = new URL(window.location.href).searchParams.get("dan");
    const day = date ? visibleDays.get(date) : initialDay;
    if (day) showDay(day);
});

if (typeof dialog.showModal === "function") {
    days.addEventListener("dblclick", (event) => {
        if (!event.target.closest("a.day") || !plainClick(event)) return;
        event.preventDefault();
        dialog.showModal();
    });
}
