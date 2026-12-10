const pto = document.getElementById("id_requested_pto");
const { kind, start, end } = pto.form.elements;
const { year, remaining, dateStyle } = JSON.parse(document.getElementById("pto-balances").textContent);

function parseDate(value) {
    const dotted = /^(\d{1,2})\.(\d{1,2})\.(\d{4})\.?$/.exec(value);
    const slashed = dateStyle === "us" && /^(\d{1,2})\/(\d{1,2})\/(\d{4})$/.exec(value);
    const parts = dotted || slashed;
    if (!parts) return null;

    const day = Number(parts[dotted ? 1 : 2]);
    const month = Number(parts[dotted ? 2 : 1]);
    const dateYear = Number(parts[3]);
    const result = new Date(0);
    result.setUTCFullYear(dateYear, month - 1, day);
    if (dateYear < 1 || result.getUTCMonth() !== month - 1 || result.getUTCDate() !== day) return null;
    return result;
}

function hasPtoBalance() {
    const startValue = start.value.trim();
    const endValue = end.value.trim();
    if (!startValue && !endValue) return (remaining[year]?.[kind.value] ?? 0) > 0;

    const firstDay = parseDate(startValue);
    const lastDay = endValue ? parseDate(endValue) : firstDay;
    const millisecondsPerDay = 24 * 60 * 60 * 1000;
    if (!firstDay || !lastDay || lastDay < firstDay || lastDay - firstDay > 365 * millisecondsPerDay) return false;

    const workdays = new Map();
    for (const day = new Date(firstDay); day <= lastDay; day.setUTCDate(day.getUTCDate() + 1)) {
        const weekday = day.getUTCDay();
        if (weekday > 0 && weekday < 6) {
            const dayYear = day.getUTCFullYear();
            workdays.set(dayYear, (workdays.get(dayYear) ?? 0) + 1);
        }
    }
    return workdays.size > 0 && Array.from(workdays).every(
        ([dayYear, days]) => (remaining[dayYear]?.[kind.value] ?? 0) >= days,
    );
}

let optedOut = hasPtoBalance() && !pto.checked;

function updatePto() {
    const available = hasPtoBalance();
    pto.disabled = !available;
    pto.checked = available && !optedOut;
}

pto.addEventListener("change", () => { optedOut = !pto.checked; });
kind.addEventListener("change", () => {
    optedOut = false;
    updatePto();
});
start.addEventListener("input", updatePto);
end.addEventListener("input", updatePto);
updatePto();
