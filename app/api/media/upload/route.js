import { NextResponse } from "next/server";
import { lookup } from "node:dns/promises";
import { isIP } from "node:net";
import { maivideoEndpoint, maivideoHeaders } from "@/lib/config";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

const MAX_FILES = 30;
const MAX_FILE_BYTES = 25 * 1024 * 1024;
const MEDIA_UPLOAD_TIMEOUT_MS = 120_000;
const REMOTE_IMAGE_FETCH_TIMEOUT_MS = 15_000;
const MAX_REMOTE_REDIRECTS = 4;
const IMAGE_EXTENSIONS = new Set([".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp", ".tif", ".tiff"]);
const IMAGE_MIME_EXTENSIONS = new Map([
  ["image/jpeg", ".jpg"], ["image/jpg", ".jpg"], ["image/png", ".png"],
  ["image/webp", ".webp"], ["image/gif", ".gif"], ["image/avif", ".avif"],
  ["image/bmp", ".bmp"], ["image/tiff", ".tiff"]
]);

function isImageFile(file) {
  if (file?.type?.toLowerCase().startsWith("image/")) return true;
  const name = String(file?.name || "").toLowerCase();
  const extension = name.slice(name.lastIndexOf("."));
  return IMAGE_EXTENSIONS.has(extension);
}

function isUploadFile(value) {
  return Boolean(value && typeof value === "object" && typeof value.arrayBuffer === "function" && typeof value.name === "string");
}

function isPublicIpAddress(value) {
  const address = String(value || "").toLowerCase().split("%")[0];
  const family = isIP(address);
  if (family === 4) {
    const [a, b, c] = address.split(".").map(Number);
    return !(
      a === 0 || a === 10 || a === 127 || a >= 224 ||
      (a === 100 && b >= 64 && b <= 127) ||
      (a === 169 && b === 254) ||
      (a === 172 && b >= 16 && b <= 31) ||
      (a === 192 && b === 0 && c === 0) ||
      (a === 192 && b === 0 && c === 2) ||
      (a === 192 && b === 88 && c === 99) ||
      (a === 192 && b === 168) ||
      (a === 198 && (b === 18 || b === 19)) ||
      (a === 198 && b === 51 && c === 100) ||
      (a === 203 && b === 0 && c === 113)
    );
  }
  if (family === 6) {
    return !(
      address === "::" || address === "::1" || address.startsWith("::ffff:") ||
      address.startsWith("64:ff9b:") || address.startsWith("2001:db8:") ||
      address.startsWith("2001:10:") || address.startsWith("2001:0:") ||
      address.startsWith("fc") || address.startsWith("fd") ||
      /^fe[89ab]/.test(address) || address.startsWith("ff")
    );
  }
  return false;
}

async function validateRemoteImageUrl(value) {
  let parsed;
  try {
    parsed = new URL(String(value || "").trim());
  } catch {
    throw new Error("Nguồn ảnh không phải URL hợp lệ.");
  }
  if (!/^https?:$/.test(parsed.protocol) || parsed.username || parsed.password) {
    throw new Error("Chỉ nhập ảnh từ URL HTTP hoặc HTTPS công khai.");
  }
  if (parsed.port && parsed.port !== (parsed.protocol === "https:" ? "443" : "80")) {
    throw new Error("URL ảnh dùng cổng mạng không được hỗ trợ.");
  }
  const hostname = parsed.hostname.replace(/^\[|\]$/g, "").toLowerCase();
  if (!hostname || hostname === "localhost" || /\.(?:localhost|local|internal|test)$/.test(hostname)) {
    throw new Error("Không thể tải ảnh từ địa chỉ mạng nội bộ.");
  }
  const directFamily = isIP(hostname);
  if (directFamily) {
    if (!isPublicIpAddress(hostname)) throw new Error("Không thể tải ảnh từ địa chỉ mạng nội bộ.");
    return parsed;
  }
  let addresses;
  try {
    addresses = await lookup(hostname, { all: true, verbatim: true });
  } catch {
    throw new Error("Không phân giải được địa chỉ nguồn ảnh.");
  }
  if (!addresses.length || addresses.some((item) => !isPublicIpAddress(item.address))) {
    throw new Error("Nguồn ảnh trỏ tới địa chỉ mạng nội bộ hoặc không công khai.");
  }
  return parsed;
}

function filenameForRemoteImage(url, extension, index) {
  let base = "";
  try {
    base = decodeURIComponent(new URL(url).pathname.split("/").pop() || "");
  } catch { /* Use a generated filename for unusual source URLs. */ }
  base = base.replace(/\.[^.]*$/, "").replace(/[^\p{L}\p{N}._-]+/gu, "-").replace(/^[-_.]+|[-_.]+$/g, "").slice(0, 90);
  return `${base || `reference-image-${index + 1}`}${extension}`;
}

async function readImageResponse(response) {
  const reader = response.body?.getReader();
  if (!reader) throw new Error("Nguồn ảnh trả về nội dung rỗng.");
  const chunks = [];
  let size = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > MAX_FILE_BYTES) {
        await reader.cancel();
        throw new Error("Ảnh nguồn vượt giới hạn 25 MB.");
      }
      chunks.push(Buffer.from(value));
    }
  } finally {
    reader.releaseLock();
  }
  if (!size) throw new Error("Nguồn ảnh trả về nội dung rỗng.");
  return Buffer.concat(chunks, size);
}

async function fetchRemoteImage(sourceUrl, index) {
  let currentUrl = String(sourceUrl || "").trim();
  let response;
  for (let redirect = 0; redirect <= MAX_REMOTE_REDIRECTS; redirect += 1) {
    const parsed = await validateRemoteImageUrl(currentUrl);
    response = await fetch(parsed, {
      cache: "no-store",
      redirect: "manual",
      headers: {
        Accept: "image/avif,image/webp,image/png,image/jpeg,image/gif,image/*;q=0.8,*/*;q=0.5",
        "User-Agent": "Mozilla/5.0 (compatible; DolaStudio/1.0; +https://localhost)"
      },
      signal: AbortSignal.timeout(REMOTE_IMAGE_FETCH_TIMEOUT_MS)
    });
    if (![301, 302, 303, 307, 308].includes(response.status)) break;
    const location = response.headers.get("location");
    await response.body?.cancel().catch(() => {});
    if (!location || redirect === MAX_REMOTE_REDIRECTS) {
      throw new Error("Nguồn ảnh chuyển hướng quá nhiều lần.");
    }
    currentUrl = new URL(location, parsed).toString();
  }
  if (!response?.ok) throw new Error(`Không tải được ảnh từ nguồn (HTTP ${response?.status || 0}).`);
  const mimeType = String(response.headers.get("content-type") || "").split(";", 1)[0].trim().toLowerCase();
  const extension = IMAGE_MIME_EXTENSIONS.get(mimeType);
  if (!extension) throw new Error("Nguồn được chọn không trả về ảnh raster được hỗ trợ.");
  const contentLength = Number(response.headers.get("content-length") || 0);
  if (contentLength > MAX_FILE_BYTES) throw new Error("Ảnh nguồn vượt giới hạn 25 MB.");
  const bytes = await readImageResponse(response);
  return {
    file: new Blob([bytes], { type: mimeType }),
    name: filenameForRemoteImage(currentUrl, extension, index),
    type: mimeType,
    size: bytes.length
  };
}

function payloadMessage(payload, status) {
  if (payload && typeof payload === "object") {
    if (typeof payload.detail === "string") return payload.detail;
    if (typeof payload.error === "string") return payload.error;
    if (typeof payload.message === "string") return payload.message;
  }
  return "MaiVideo trả về HTTP " + status;
}

function rememberAuthToken(response, request) {
  const token = request.headers.get("x-maivideo-auth-token")?.trim();
  if (!token) return response;
  response.cookies.set("dola-maivideo-auth", token, {
    httpOnly: true,
    sameSite: "lax",
    secure: process.env.NODE_ENV === "production",
    path: "/",
    maxAge: 60 * 60 * 24 * 7
  });
  return response;
}

export async function POST(request) {
  const uploads = [];
  const seen = new Set();
  const sourceUrls = [];
  const contentType = String(request.headers.get("content-type") || "").toLowerCase();
  if (contentType.includes("application/json")) {
    let payload;
    try {
      payload = await request.json();
    } catch {
      return NextResponse.json({ error: "Dữ liệu nhập ảnh không hợp lệ" }, { status: 400 });
    }
    const values = payload?.source_urls ?? payload?.urls ?? [];
    if (!Array.isArray(values)) {
      return NextResponse.json({ error: "Danh sách URL ảnh không hợp lệ" }, { status: 400 });
    }
    sourceUrls.push(...values.map((value) => String(value || "").trim()).filter(Boolean));
  } else {
    let formData;
    try {
      formData = await request.formData();
    } catch {
      return NextResponse.json({ error: "Dữ liệu upload không hợp lệ" }, { status: 400 });
    }
    for (const value of formData.getAll("files")) {
      if (!isUploadFile(value) || seen.has(value)) continue;
      seen.add(value);
      uploads.push({ file: value, name: value.name || "reference-image.png", type: value.type, size: value.size });
    }
    const singleFile = formData.get("file");
    if (isUploadFile(singleFile) && !seen.has(singleFile)) {
      seen.add(singleFile);
      uploads.push({ file: singleFile, name: singleFile.name || "reference-image.png", type: singleFile.type, size: singleFile.size });
    }
    sourceUrls.push(...formData.getAll("source_urls").map((value) => String(value || "").trim()).filter(Boolean));
  }

  if (sourceUrls.length + uploads.length > MAX_FILES) {
    return NextResponse.json({ error: "Mỗi lần chỉ được thêm tối đa 30 ảnh" }, { status: 422 });
  }
  if (sourceUrls.some((url) => url.length > 4096)) {
    return NextResponse.json({ error: "URL ảnh nguồn quá dài hoặc không hợp lệ" }, { status: 422 });
  }
  if (!sourceUrls.length && !uploads.length) {
    return NextResponse.json({ error: "Hãy chọn, dán hoặc kéo thả ít nhất một ảnh" }, { status: 400 });
  }

  for (let index = 0; index < sourceUrls.length; index += 4) {
    try {
      const imported = await Promise.all(sourceUrls.slice(index, index + 4).map(
        (url, offset) => fetchRemoteImage(url, index + offset)
      ));
      uploads.push(...imported);
    } catch (error) {
      return NextResponse.json(
        { error: error?.name === "TimeoutError"
          ? "Nguồn ảnh phản hồi quá lâu; hãy thử lại hoặc chọn ảnh từ máy."
          : error?.message || "Không tải được ảnh từ nguồn được chọn." },
        { status: 422 }
      );
    }
  }

  const invalidFiles = uploads.filter((upload) => !isImageFile({ type: upload.type, name: upload.name }));
  if (invalidFiles.length) {
    return NextResponse.json(
      { error: "Chỉ chấp nhận file ảnh: " + invalidFiles.slice(0, 3).map((upload) => upload.name || "(không tên)").join(", ") },
      { status: 422 }
    );
  }
  const oversizedFile = uploads.find((upload) => Number(upload.size || 0) > MAX_FILE_BYTES);
  if (oversizedFile) {
    return NextResponse.json({ error: "Mỗi ảnh tối đa 25 MB: " + (oversizedFile.name || "file ảnh") }, { status: 422 });
  }

  const upstreamFormData = new FormData();
  uploads.forEach((upload) => upstreamFormData.append("files", upload.file, upload.name || "reference-image.png"));
  try {
    const response = await fetch(maivideoEndpoint("/api/video-library/upload"), {
      method: "POST",
      cache: "no-store",
      headers: maivideoHeaders(request),
      body: upstreamFormData,
      signal: AbortSignal.timeout(MEDIA_UPLOAD_TIMEOUT_MS)
    });
    const raw = await response.text();
    let payload = {};
    try {
      payload = raw ? JSON.parse(raw) : {};
    } catch {
      payload = { detail: raw.slice(0, 300) };
    }
    if (!response.ok) {
      return NextResponse.json({ error: payloadMessage(payload, response.status) }, { status: response.status });
    }

    const upstreamItems = Array.isArray(payload.items)
      ? payload.items
      : payload.item
        ? [payload.item]
        : [];
    const items = upstreamItems.map((item, index) => {
      if (!item || typeof item !== "object") return item;
      const { file_path: _filePath, ...safeItem } = item;
      const originalFileName = String(uploads[index]?.name || "").trim();
      return originalFileName
        ? { ...safeItem, original_file_name: originalFileName }
        : safeItem;
    });
    const result = NextResponse.json(
      {
        success: true,
        item: items[0] || null,
        items,
        uploaded_count: Number(payload.uploaded_count || items.length),
        errors: Array.isArray(payload.errors) ? payload.errors : []
      },
      { headers: { "Cache-Control": "no-store" } }
    );
    return rememberAuthToken(result, request);
  } catch (error) {
    return NextResponse.json(
      { error: error?.name === "TimeoutError"
        ? "MaiVideo tải ảnh quá lâu (đã chờ 120 giây)"
        : "Không kết nối được MaiVideo API tại MAIVIDEO_PUBLIC_URL" },
      { status: 503 }
    );
  }
}
