export function retiredSeedance() {
  return Response.json(
    { error: "Đã ngừng đăng nhập và tạo video Seedance Dola. Vui lòng chọn Muse hoặc Google Flow." },
    { status: 410 },
  );
}
