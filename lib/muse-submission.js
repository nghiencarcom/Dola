import { NextResponse } from "next/server";
import { gatewayAdminHeaders, gatewayEndpoint } from "@/lib/config";
import { createPencilSketches, MaiVideoImageGenerationError } from "@/lib/maivideo-image-generation";
import { resolveTaskAccess, taskAccessErrorResponse, taskOwnerHeaders } from "@/lib/task-access";

const ALLOWED_DURATIONS = new Set([5, 10, 15]);
const ALLOWED_RATIOS = new Set(["9:16", "16:9", "1:1", "4:3", "3:4"]);
const ALLOWED_REFERENCE_MODES = new Set(["none", "sketch"]);

async function readPayload(response) {
  const raw = await response.text();
  if (!raw) return {};
  try {
    return JSON.parse(raw);
  } catch {
    return { detail: raw.slice(0, 300) };
  }
}

export async function handleMuseSubmission(request, { single = false } = {}) {
  let body;
  try {
    body = await request.json();
  } catch {
    return NextResponse.json({ error: "Body JSON không hợp lệ" }, { status: 400 });
  }

  const mediaType = String(body?.media_type || "").trim().toLowerCase();
  if (!["image", "video"].includes(mediaType)) {
    return NextResponse.json({ error: "media_type phải là image hoặc video" }, { status: 422 });
  }
  const prompt = String(body?.prompt || "").trim();
  const prompts = Array.isArray(body?.prompts)
    ? body.prompts.map((value) => String(value || "").trim())
    : [];
  if (single && !prompt) {
    return NextResponse.json({ error: "Hãy nhập một prompt tạo ảnh hoặc video" }, { status: 422 });
  }
  if (!single && (!prompts.length || prompts.some((value) => !value))) {
    return NextResponse.json({ error: "Hãy nhập ít nhất một prompt" }, { status: 422 });
  }
  if (!single && prompts.length > 100) {
    return NextResponse.json({ error: "Một batch tối đa 100 prompt" }, { status: 422 });
  }

  const referenceImages = Array.isArray(body?.reference_images) ? body.reference_images : [];
  const referenceImageNames = Array.isArray(body?.reference_image_names) ? body.reference_image_names : [];
  if (referenceImages.length > 30) {
    return NextResponse.json({ error: "Mỗi tác vụ tối đa 30 ảnh tham chiếu" }, { status: 422 });
  }
  const requestedReferenceMode = String(body?.reference_image_mode || "none").trim().toLowerCase();
  const referenceImageMode = mediaType === "video" && requestedReferenceMode === "sketch"
    ? "sketch"
    : "none";
  if (mediaType === "video" && body?.reference_image_mode != null
    && !ALLOWED_REFERENCE_MODES.has(requestedReferenceMode)) {
    return NextResponse.json({ error: "Xử lý ảnh tham chiếu chỉ nhận none hoặc sketch" }, { status: 422 });
  }
  if (referenceImageMode === "sketch" && referenceImages.some((value) => !/^https?:\/\//i.test(String(value || "").trim()))) {
    return NextResponse.json({ error: "Chế độ ảnh chì cần URL ảnh công khai; ảnh base64 dùng được khi xử lý ảnh tham chiếu ở chế độ none." }, { status: 422 });
  }
  const requestedRatio = String(body?.ratio || "9:16");
  if (!ALLOWED_RATIOS.has(requestedRatio)) {
    return NextResponse.json({ error: "Tỷ lệ khung hình không hợp lệ" }, { status: 422 });
  }
  const requestedDuration = body?.duration == null || body.duration === ""
    ? 10
    : Number(body.duration);
  if (mediaType === "video" && !ALLOWED_DURATIONS.has(requestedDuration)) {
    return NextResponse.json({ error: "Thời lượng video Muse chỉ hỗ trợ 5s, 10s hoặc 15s" }, { status: 422 });
  }

  const access = await resolveTaskAccess(request);
  if (!access.ok) return taskAccessErrorResponse(NextResponse, access);

  let normalizedReferences = referenceImages;
  if (referenceImageMode === "sketch" && referenceImages.length) {
    try {
      normalizedReferences = await createPencilSketches({
        referenceUrls: referenceImages,
        request,
        sessionId: access.user?.session_id,
        ownerId: access.ownerId,
      });
    } catch (error) {
      const status = error instanceof MaiVideoImageGenerationError
        ? Math.min(Math.max(Number(error.status) || 502, 400), 599)
        : 502;
      return NextResponse.json(
        {
          error: error?.message || "Không thể tạo ảnh chì đen trắng cho ảnh tham chiếu.",
          code: error?.code || "MAIVIDEO_IMAGE_GENERATION_FAILED",
          referenceImageMode,
        },
        { status },
      );
    }
  }

  const submission = { ...body };
  delete submission.prompts;
  delete submission.prompt;
  delete submission.billing_reservation_id;
  delete submission.billing_job_id;
  delete submission.billing_quantity;
  delete submission.billing_chargeable;
  submission.media_type = mediaType;
  submission.reference_image_mode = referenceImageMode;
  submission.reference_image_names = referenceImageNames;
  submission.reference_images = normalizedReferences;
  submission.duration = mediaType === "video" ? requestedDuration : null;
  submission.ratio = requestedRatio;
  if (single) submission.prompt = prompt;
  else submission.prompts = prompts;

  const ownerEmail = String(access.user?.email || "").trim().toLowerCase();

  try {
    const response = await fetch(gatewayEndpoint(single
      ? "/api/admin/muse/generations"
      : "/api/admin/muse/batches"), {
      method: "POST",
      cache: "no-store",
      headers: {
        ...taskOwnerHeaders(access.ownerId, request, ownerEmail),
        ...gatewayAdminHeaders(request),
        "Content-Type": "application/json",
      },
      body: JSON.stringify(submission),
      signal: AbortSignal.timeout(60000),
    });
    const payload = await readPayload(response);
    if (!response.ok) {
      return NextResponse.json(
        { error: payload.detail || payload.error || "Không thể gửi yêu cầu Muse" },
        { status: response.status, headers: { "Cache-Control": "no-store" } },
      );
    }

    return NextResponse.json(payload, {
      status: response.status,
      headers: { "Cache-Control": "no-store" },
    });
  } catch (error) {
    return NextResponse.json(
      {
        error: error?.name === "TimeoutError"
          ? "Gateway không phản hồi kịp thời"
          : "Không kết nối được Dola Gateway ở cổng 8200",
      },
      { status: 503 },
    );
  }
}
