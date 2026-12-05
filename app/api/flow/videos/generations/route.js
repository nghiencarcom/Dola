import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";
import { resolveTaskAccess, taskAccessErrorResponse, taskOwnerHeaders } from "@/lib/task-access";
import { createPencilSketches, MaiVideoImageGenerationError } from "@/lib/maivideo-image-generation";
import { ensureSketchColorRestoration, normalizeCharacterColorDescription } from "@/lib/seedance-prompt";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

function errorMessage(payload, status) {
  if (payload && typeof payload === "object") {
    if (typeof payload.detail === "string") return payload.detail;
    if (typeof payload.error === "string") return payload.error;
    if (typeof payload.message === "string") return payload.message;
  }
  return "Gateway trả về HTTP " + status;
}

export async function POST(request) {
  let body;
  try {
    body = await request.json();
  } catch {
    return NextResponse.json({ error: "Body JSON không hợp lệ" }, { status: 400 });
  }

  const prompt = String(body?.prompt || "").trim();
  const duration = Number(body?.duration ?? 8);
  const ratio = String(body?.ratio || "16:9");
  const resolution = String(body?.resolution || "720p");
  const referenceMode = String(body?.reference_mode || "ingredients").trim().toLowerCase();
  const accountEmail = String(body?.account_email || "").trim();
  if (!prompt) return NextResponse.json({ error: "Hãy nhập prompt tạo video." }, { status: 422 });
  if (prompt.length > 12000) return NextResponse.json({ error: "Prompt Flow tối đa 12.000 ký tự." }, { status: 422 });
  if (!Number.isInteger(duration) || duration < 5 || duration > 15) return NextResponse.json({ error: "Thời lượng Omni 1.2 Flash chỉ hỗ trợ từ 5s đến 15s." }, { status: 422 });
  if (resolution !== "720p") return NextResponse.json({ error: "Luồng Google Flow hiện chỉ cấu hình 720p." }, { status: 422 });
  if (accountEmail && !/^\S+@\S+\.\S+$/.test(accountEmail)) {
    return NextResponse.json({ error: "Email profile Google không hợp lệ." }, { status: 422 });
  }
  if (!["9:16", "16:9", "1:1", "4:3", "3:4"].includes(ratio)) {
    return NextResponse.json({ error: "Tỷ lệ khung hình không hợp lệ." }, { status: 422 });
  }

  const references = Array.isArray(body?.reference_images) ? body.reference_images : [];
  const referenceNames = Array.isArray(body?.reference_image_names) ? body.reference_image_names : [];
  if (!["ingredients", "frames"].includes(referenceMode)) {
    return NextResponse.json({ error: "Kiểu ảnh tham chiếu Flow phải là ingredients hoặc frames." }, { status: 422 });
  }
  if (references.length > 10) {
    return NextResponse.json({ error: "Omni 1.2 Flash Flow hỗ trợ tối đa 10 ảnh tham chiếu." }, { status: 422 });
  }
  if (referenceMode === "frames" && references.length !== 2) {
    return NextResponse.json({ error: "Frames cần đúng 2 ảnh tham chiếu." }, { status: 422 });
  }
  const referenceImageMode = String(body?.reference_image_mode ?? body?.referenceImageMode ?? "none").trim().toLowerCase() === "sketch"
    ? "sketch"
    : "none";
  if (referenceImageMode === "sketch" && references.some((value) => !/^https?:\/\//i.test(String(value || "").trim()))) {
    return NextResponse.json({ error: "Chế độ ảnh chì cần URL ảnh công khai; ảnh base64 dùng được khi xử lý ảnh tham chiếu ở chế độ none." }, { status: 422 });
  }
  const characterColorDescription = normalizeCharacterColorDescription(
    body?.character_color_description ?? body?.characterColorDescription ?? ""
  );

  const access = await resolveTaskAccess(request);
  if (!access.ok) return taskAccessErrorResponse(NextResponse, access);

  let generationReferences = references;
  let generationPrompt = prompt;
  if (referenceImageMode === "sketch" && references.length) {
    try {
      generationReferences = await createPencilSketches({
        referenceUrls: references,
        request,
        sessionId: access.user?.session_id,
        ownerId: access.ownerId,
      });
      if (generationReferences.length !== references.length) {
        throw new Error(`MaiVideo trả về thiếu ảnh chì (${generationReferences.length}/${references.length}).`);
      }
      generationPrompt = ensureSketchColorRestoration(prompt, characterColorDescription, 12000);
    } catch (error) {
      const status = error instanceof MaiVideoImageGenerationError
        ? Math.min(Math.max(Number(error.status) || 502, 400), 599)
        : 502;
      return NextResponse.json({
        error: error?.message || "Không thể xử lý ảnh tham chiếu thành ảnh chì đen trắng.",
        code: error?.code || "MAIVIDEO_IMAGE_GENERATION_FAILED",
        referenceImageMode,
      }, { status });
    }
  }

  try {
    const response = await fetch(gatewayEndpoint("/api/admin/flow/videos/generations"), {
      method: "POST",
      cache: "no-store",
      headers: {
        ...taskOwnerHeaders(access.ownerId, request, String(access.user?.email || "").trim().toLowerCase()),
        ...gatewayAdminHeaders(request),
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        prompt: generationPrompt,
        model: "flow-omni-1.2-flash",
        duration,
        resolution,
        ratio,
        reference_mode: referenceMode,
        reference_images: generationReferences,
        reference_image_names: referenceNames,
        ...(accountEmail ? { account_email: accountEmail } : {}),
      }),
      signal: AbortSignal.timeout(20000),
    });
    const raw = await response.text();
    let payload = {};
    try {
      payload = raw ? JSON.parse(raw) : {};
    } catch {
      payload = { detail: raw.slice(0, 300) };
    }
    if (!response.ok) {
      return NextResponse.json(
        { error: errorMessage(payload, response.status) },
        { status: response.status, headers: { "Cache-Control": "no-store" } },
      );
    }
    return NextResponse.json(payload, {
      status: response.status,
      headers: { "Cache-Control": "no-store" },
    });
  } catch (error) {
    return NextResponse.json({
      error: error?.name === "TimeoutError"
        ? "Gateway không phản hồi kịp thời"
        : "Không kết nối được Dola Gateway ở cổng 8200",
    }, { status: 503 });
  }
}
