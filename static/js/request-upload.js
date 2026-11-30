const uploadSection = document.querySelector("#request-upload");
const uploadForm = uploadSection.querySelector("form");
const attachments = document.querySelector("#id_attachments");
const draftForm = document.querySelector("#request-draft");
const saveButton = draftForm.querySelector("button[type=submit]");
const uploadButton = uploadForm.querySelector("button[type=submit]");
const feedback = document.querySelector("#upload-feedback");

uploadSection.hidden = false;
uploadForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (uploadButton.disabled) return;

    const payload = new FormData(uploadForm);
    uploadButton.disabled = true;
    saveButton.disabled = true;
    feedback.textContent = "Загружаем файл…";
    try {
        const response = await fetch(uploadForm.action, {method: "POST", body: payload});
        const result = await response.json();
        if (!response.ok) {
            feedback.textContent = result.message || "Не удалось загрузить файл.";
            return;
        }
        const label = payload.get("file").name;
        const option = new Option(label, result.id, false, true);
        attachments.add(option);
        uploadForm.reset();
        feedback.textContent = "Файл загружен и выбран в поле «Вложения».";
    } catch {
        feedback.textContent = "Не удалось завершить загрузку. Проверьте соединение или обновите страницу.";
    } finally {
        uploadButton.disabled = false;
        saveButton.disabled = false;
    }
});
