const MAX_IMAGES = 12;
const MAX_UPLOAD_BYTES = 10 * 1024 * 1024;
type MediaType = "image/png" | "image/jpeg";
type DraftImage = {file: File; mediaType: MediaType};
const NO_IMAGES: readonly DraftImage[] = [];

export type ChatImage = {image_id: string; name: string};

function mediaType(file: File): MediaType | undefined {
  if (file.type === "image/png" || file.type === "image/jpeg") return file.type;
  if (file.type && file.type !== "application/octet-stream") return;
  if (/\.png$/i.test(file.name)) return "image/png";
  if (/\.jpe?g$/i.test(file.name)) return "image/jpeg";
}

function imageData(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const url = reader.result as string;
      resolve(url.slice(url.indexOf(",") + 1));
    };
    reader.onerror = () => reject(new Error("Couldn’t read an attached image. Remove it and try attaching it again."));
    reader.readAsDataURL(file);
  });
}

export async function encodeImages(images: readonly DraftImage[]) {
  return Promise.all(images.map(async ({file, mediaType}) => ({
    name: file.name || "Image", media_type: mediaType, data: await imageData(file),
  })));
}

export function createImageComposer(root: HTMLElement, prompt: HTMLTextAreaElement, onChange: () => void) {
  const picker = root.querySelector<HTMLInputElement>("#image-picker")!;
  const attach = root.querySelector<HTMLButtonElement>("#attach-image")!;
  const strip = root.querySelector<HTMLElement>("#draft-images")!;
  const status = root.querySelector<HTMLElement>("#image-status")!;
  const drafts = new Map<string, readonly DraftImage[]>();
  let key = "";
  let enabled = false;
  let urls: string[] = [];
  const current = () => drafts.get(key) ?? NO_IMAGES;

  function setEnabled(value: boolean) {
    enabled = value;
    attach.disabled = !enabled;
    strip.querySelectorAll("button").forEach(button => button.disabled = !enabled);
  }

  function render() {
    urls.forEach(url => URL.revokeObjectURL(url));
    urls = [];
    const images = current();
    strip.hidden = !images.length;
    strip.replaceChildren(...images.map(({file}, index) => {
      const item = document.createElement("li");
      const preview = document.createElement("img");
      const url = URL.createObjectURL(file);
      urls.push(url);
      preview.src = url;
      preview.alt = "";
      const name = document.createElement("span");
      name.textContent = file.name || "Image";
      name.title = name.textContent;
      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = "×";
      remove.setAttribute("aria-label", "Remove " + name.textContent);
      remove.onclick = () => {
        drafts.set(key, current().filter((_, position) => position !== index));
        status.textContent = "";
        render();
        attach.focus();
      };
      item.append(preview, name, remove);
      return item;
    }));
    setEnabled(enabled);
    onChange();
  }

  function add(files: FileList | File[]) {
    if (!enabled || !files.length) return;
    const images = current();
    if (images.length + files.length > MAX_IMAGES) {
      status.textContent = `Attach up to ${MAX_IMAGES} images per message.`;
      return;
    }
    const next = [...images];
    for (const file of files) {
      const type = mediaType(file);
      if (!type || !file.size) {
        status.textContent = "Choose a PNG or JPEG image.";
        return;
      }
      next.push({file, mediaType:type});
    }
    if (next.reduce((total, image) => total + image.file.size, 0) > MAX_UPLOAD_BYTES) {
      status.textContent = "Attachments can total up to 10 MiB per message.";
      return;
    }
    status.textContent = "";
    drafts.set(key, next);
    render();
  }

  attach.onclick = () => picker.click();
  picker.onchange = () => {
    if (picker.files) add(picker.files);
    picker.value = "";
  };
  prompt.addEventListener("paste", event => {
    const clipboard = event.clipboardData;
    if (!enabled || !clipboard?.files.length) return;
    const images = Array.from(clipboard.files).filter(file => !!mediaType(file));
    if (!images.length) return;
    if (!clipboard.getData("text/plain")) event.preventDefault();
    add(images);
  });
  root.addEventListener("dragover", event => {
    if (!event.dataTransfer?.types.includes("Files")) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = enabled ? "copy" : "none";
  });
  root.addEventListener("drop", event => {
    if (!event.dataTransfer?.files.length) return;
    event.preventDefault();
    add(event.dataTransfer.files);
  });

  return {
    current,
    setEnabled,
    select(draftKey: string) {
      if (key === draftKey) return;
      key = draftKey;
      status.textContent = "";
      render();
    },
    accept(draftKey: string, images: readonly DraftImage[]) {
      if (drafts.get(draftKey) !== images) return;
      drafts.delete(draftKey);
      if (key === draftKey) render();
    },
  };
}

export function transcriptImages(runId: string, images: ChatImage[]) {
  const strip = document.createElement("div");
  strip.className = "sent-images";
  for (const image of images) {
    const url = "/api/runs/" + encodeURIComponent(runId) + "/images/" + encodeURIComponent(image.image_id);
    const link = document.createElement("a");
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener";
    link.title = image.name;
    const preview = document.createElement("img");
    preview.src = url;
    preview.alt = image.name;
    preview.loading = "lazy";
    preview.decoding = "async";
    link.append(preview);
    strip.append(link);
  }
  return strip;
}
