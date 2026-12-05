import { NextResponse } from "next/server";
import {
  resolveTaskAccess,
  taskAccessErrorResponse
} from "@/lib/task-access";
import {
  deleteUserMaiVideoImageApiKey,
  getUserMaiVideoImageApiKeyStatus,
  saveUserMaiVideoImageApiKey
} from "@/lib/user-maivideo-image-api-key-store";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

const NO_CACHE = {
  "Cache-Control": "no-store, no-cache, must-revalidate",
  Pragma: "no-cache"
};
async function getOwnerAccess(request) {
  const access = await resolveTaskAccess(request);
  if (!access.ok) return { response: taskAccessErrorResponse(NextResponse, access) };
  return { ownerId: access.ownerId };
}

function errorResponse(error, fallback) {
  return NextResponse.json(
    { error: error?.message || fallback },
    { status: 500, headers: NO_CACHE }
  );
}

export async function GET(request) {
  const access = await getOwnerAccess(request);
  if (access.response) return access.response;
  try {
    const status = await getUserMaiVideoImageApiKeyStatus(access.ownerId);
    return NextResponse.json(status, { headers: NO_CACHE });
  } catch (error) {
    return errorResponse(error, "Không thể tải trạng thái API key MaiVideo.");
  }
}

export async function PUT(request) {
  const access = await getOwnerAccess(request);
  if (access.response) return access.response;

  let body;
  try {
    body = await request.json();
  } catch {
    return NextResponse.json({ error: "Body JSON không hợp lệ" }, { status: 400, headers: NO_CACHE });
  }
  const apiKey = String(body?.api_key || "").trim();
  if (!apiKey || apiKey.length > 512) {
    return NextResponse.json(
      { error: "API key cần có từ 1 đến 512 ký tự" },
      { status: 422, headers: NO_CACHE }
    );
  }

  try {
    const status = await saveUserMaiVideoImageApiKey(access.ownerId, apiKey);
    return NextResponse.json(status, { headers: NO_CACHE });
  } catch (error) {
    return errorResponse(error, "Không thể lưu API key MaiVideo.");
  }
}

export async function DELETE(request) {
  const access = await getOwnerAccess(request);
  if (access.response) return access.response;
  try {
    await deleteUserMaiVideoImageApiKey(access.ownerId);
    return NextResponse.json({ ok: true }, { headers: NO_CACHE });
  } catch (error) {
    return errorResponse(error, "Không thể xóa API key MaiVideo.");
  }
}
