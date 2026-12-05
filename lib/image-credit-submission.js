import { NextResponse } from "next/server";
import {
  commitImageCredits,
  MaiVideoImageCreditError,
  releaseImageCredits,
  reserveImageCredits,
} from "@/lib/maivideo-image-credit";

export async function readSubmissionPayload(response) {
  const raw = await response.text();
  try {
    return raw ? JSON.parse(raw) : {};
  } catch {
    return { detail: raw.slice(0, 300) };
  }
}

export async function submitWithImageCredits({ request, quantity, ratio, provider, submit, deferUntilCompletion = false }) {
  const responseHeaders = { "Cache-Control": "no-store" };
  let reservation;
  try {
    reservation = await reserveImageCredits({ request, quantity, ratio, provider });
  } catch (error) {
    return NextResponse.json({
      error: error?.message || "Không thể giữ credit ảnh MaiVideo.",
      code: "MAIVIDEO_IMAGE_CREDIT_RESERVE_FAILED",
    }, {
      status: error instanceof MaiVideoImageCreditError
        ? Math.min(Math.max(Number(error.status) || 502, 400), 599) : 502,
      headers: responseHeaders,
    });
  }

  let response;
  let payload;
  try {
    response = await (deferUntilCompletion ? submit(reservation) : submit());
    payload = await readSubmissionPayload(response);
  } catch {
    // A lost response does not prove the Gateway rejected the job. Keep the
    // reservation so an accepted generation cannot be refunded by a timeout.
    return NextResponse.json({
      error: "Chưa xác định Gateway đã nhận tác vụ hay chưa. Credit ảnh vẫn đang được giữ; hãy kiểm tra hàng đợi trước khi gửi lại.",
      image_credit: { status: "acceptance_pending", units: reservation.quantity },
    }, { status: 503, headers: responseHeaders });
  }

  if (!response.ok) {
    if (response.status >= 500) {
      return NextResponse.json({
        error: "Gateway báo lỗi hệ thống; chưa xác định tác vụ đã được nhận hay chưa. Credit ảnh vẫn đang được giữ; hãy kiểm tra hàng đợi trước khi gửi lại.",
        image_credit: { status: "acceptance_pending", units: reservation.quantity },
      }, { status: response.status, headers: responseHeaders });
    }
    let releasePending = false;
    try {
      await releaseImageCredits({
        request, reservation,
        reason: payload.detail || payload.error || "Gateway từ chối tác vụ tạo ảnh",
      });
    } catch {
      releasePending = true;
    }
    return NextResponse.json({
      error: (payload.detail || payload.error || "Gateway từ chối tác vụ tạo ảnh")
        + (releasePending ? " MaiVideo chưa xác nhận hoàn credit ảnh." : ""),
      image_credit: { status: releasePending ? "release_pending" : "released" },
    }, { status: response.status, headers: responseHeaders });
  }

  if (deferUntilCompletion) {
    return NextResponse.json({
      ...payload,
      image_credit: {
        status: "reserved",
        units: reservation.quantity,
        warning: "Credit chỉ trừ khi ảnh hoàn tất và file kết quả được trả về.",
        chargeable: reservation.reservation.chargeable !== false,
      },
    }, { status: response.status, headers: responseHeaders });
  }

  let status = "committed";
  let warning = "";
  try {
    await commitImageCredits({ request, reservation });
  } catch {
    status = "commit_pending";
    warning = "Gateway đã nhận tác vụ nhưng MaiVideo chưa xác nhận commit credit ảnh. Credit đang được giữ; không gửi lại tác vụ này.";
  }
  return NextResponse.json({
    ...payload,
    image_credit: {
      status, units: reservation.quantity, warning,
      chargeable: reservation.reservation.chargeable !== false,
    },
  }, { status: response.status, headers: responseHeaders });
}
