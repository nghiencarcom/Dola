import Link from "next/link";

export const metadata = {
  metadataBase: new URL("https://seedance.maivideo.top"),
  title: "Seedance, Muse & Flow API — Tài liệu cho nhà phát triển | Dola Studio",
  description: "Hướng dẫn tích hợp API tạo video Seedance và ảnh/video Muse.ai, Google Flow bằng API key cá nhân.",
  alternates: { canonical: "/docs" },
  robots: { index: true, follow: true },
  openGraph: {
    title: "Seedance, Muse & Flow API — Dola Studio",
    description: "Tài liệu tích hợp API tạo media Seedance, Muse.ai và Google Flow bằng API key cá nhân.",
    url: "/docs",
    type: "website"
  }
};

const exampleTask = `{
  "id": "video_…",
  "status": "queued",
  "model": "seedance-2.5",
  "duration": 10,
  "prompt": "A cinematic shot of a red boat crossing a misty lake."
}`;

export default function ApiDocsPage() {
  return (
    <main className="api-docs-page">
      <header className="api-docs-header">
        <Link className="api-docs-brand" href="/" aria-label="Dola Studio — trang chủ">
          <span className="api-docs-brand-mark">D</span>
          <span>Dola Studio <small>DEVELOPER DOCS</small></span>
        </Link>
        <nav aria-label="Liên kết tài liệu">
          <a href="#quick-start">Bắt đầu</a>
          <a href="#create-video">Endpoints</a>
          <a href="/openapi.json">OpenAPI JSON</a>
          <a className="api-docs-swagger-link" href="/swagger">Swagger UI</a>
        </nav>
      </header>

      <div className="api-docs-layout">
        <aside className="api-docs-sidebar" aria-label="Mục lục">
          <span>TRÊN TRANG</span>
          <a href="#quick-start">Bắt đầu nhanh</a>
          <a href="#authentication">Xác thực</a>
          <a href="#create-video">Tạo video</a>
          <a href="#batch">Tạo hàng loạt</a>
          <a href="#muse">Muse ảnh & video</a>
          <a href="#flow">Flow ảnh & video</a>
          <a href="#muse-image">Tạo một ảnh Muse</a>
          <a href="#polling">Theo dõi task</a>
          <a href="#retry">Thử lại task</a>
          <a href="#errors">Lỗi thường gặp</a>
        </aside>

        <article className="api-docs-content">
          <p className="api-docs-eyebrow">MAIVIDEO · SEEDANCE, MUSE & FLOW API</p>
          <h1>Seedance, Muse & Flow API</h1>
          <p className="api-docs-lead">
            Tạo và theo dõi video Seedance, ảnh/video Muse.ai và Google Flow chỉ với API key cá nhân (<code>Authorization: Bearer</code>). Toàn bộ endpoint công khai dưới <code>/v1/*</code> đều <strong>không cần <code>X-Auth-Token</code> hay <code>X-MaiVideo-Auth-Token</code></strong> và <strong>không trừ credit MaiVideo</strong>.
            Máy đọc có thể dùng thêm đặc tả Gateway tại <a href="/openapi.json">OpenAPI JSON</a>.
          </p>
          <div className="api-docs-actions">
            <a className="api-docs-button api-docs-button-primary" href="#quick-start">Bắt đầu tích hợp</a>
            <a className="api-docs-button" href="/swagger">Mở Swagger UI</a>
          </div>

          <section className="api-docs-callout">
            <strong>API base URL</strong>
            <code>https://seedance.maivideo.top</code>
            <p>Giữ nguyên hostname này cho cả API request và URL media kết quả.</p>
          </section>

          <section className="api-docs-callout">
            <strong>Ảnh tham chiếu nhận URL hoặc Base64</strong>
            <p>Trong mọi endpoint hỗ trợ <code>reference_images</code>, mỗi phần tử có thể là URL HTTP(S) công khai, Data URI như <code>data:image/png;base64,...</code>, hoặc chuỗi Base64 thuần. Hỗ trợ JPEG, PNG và WEBP; tối đa 25 MiB mỗi ảnh và tổng 100 MiB dữ liệu Base64 đã giải mã trong một request. Nên dùng Data URI để khai báo rõ loại ảnh.</p>
            <pre><code>{`"reference_images": [
  "data:image/png;base64,BASE64_ENCODED_IMAGE"
]`}</code></pre>
          </section>

          <section id="quick-start" className="api-docs-section">
            <h2>Bắt đầu nhanh</h2>
            <ol>
              <li>Đăng nhập MaiVideo Studio, mở <strong>Cài đặt → API cá nhân</strong>. Key đầu tiên được tạo tự động khi mở mục này (mỗi tài khoản có tối đa 1 key đang hoạt động).</li>
              <li>Sao chép key trực tiếp từ danh sách key đang hoạt động bất cứ lúc nào. Nếu muốn đổi key mới, hãy thu hồi key hiện tại rồi tạo key thay thế.</li>
              <li>API key cá nhân đã gắn sẵn với tài khoản và email MaiVideo của bạn, nên <strong>mọi endpoint</strong> dưới <code>/v1/videos/*</code>, <code>/v1/muse/*</code> và <code>/v1/flow/*</code> (cả tạo ảnh, tạo video lẫn theo dõi trạng thái) chỉ cần gửi <code>Authorization: Bearer YOUR_API_KEY</code> — không cần <code>X-Auth-Token</code> hay <code>X-MaiVideo-Auth-Token</code>.</li>
            </ol>
            <p><strong>Lưu ý credit:</strong> API key chỉ xác thực và định danh người gọi, không tự cấp credit riêng. Tạo ảnh và video qua Seedance, Muse và Google Flow trên API <code>/v1/*</code> <strong>không trừ credit MaiVideo</strong> và không cần <code>X-MaiVideo-Auth-Token</code>; khả năng xử lý chỉ phụ thuộc vào quota/profile các tài khoản kết nối trên Gateway.</p>
          </section>

          <section id="authentication" className="api-docs-section">
            <h2>Xác thực</h2>
            <p>Mọi endpoint công khai dưới <code>/v1/videos</code>, <code>/v1/muse</code> và <code>/v1/flow</code> (tạo ảnh, tạo video, batch, theo dõi trạng thái và retry) chỉ yêu cầu API key cá nhân trong HTTP <code>Authorization</code> header. Key được gắn sẵn với tài khoản và email MaiVideo đã tạo key (<code>owner_id</code> / <code>owner_email</code>), vì vậy Gateway tự nhận diện đầy đủ người dùng chỉ từ API key — <strong>không cần <code>X-Auth-Token</code> và cũng không cần <code>X-MaiVideo-Auth-Token</code></strong>.</p>
            <pre><code>{`Authorization: Bearer YOUR_API_KEY`}</code></pre>
            <p>Giữ API key ở server, không đưa vào mã frontend, URL hoặc log. Mỗi tài khoản chỉ đọc và thử lại các task thuộc quyền của mình.</p>
            <p>Các endpoint giao diện Dola Studio dưới <code>/api/flow/...</code> vẫn dùng cookie phiên Studio cùng hostname; API tích hợp bên ngoài chỉ cần API key gọi các endpoint công khai <code>/v1/...</code> trên tài liệu này.</p>
          </section>

          <section id="create-video" className="api-docs-section">
            <h2>Tạo một video</h2>
            <p><code>POST /v1/videos/generations</code> nhận prompt và cấu hình video. Thành công trả về task ID ngay; việc render tiếp tục trong hàng đợi.</p>
            <div className="api-docs-endpoint"><span>POST</span><code>/v1/videos/generations</code></div>
            <h3>Request body</h3>
            <dl className="api-docs-fields">
              <div><dt><code>prompt</code> · string · bắt buộc</dt><dd>Nội dung mô tả video.</dd></div>
              <div><dt><code>model</code> · string</dt><dd>Dùng <code>seedance-2.5</code>. Đây là model Seedance hiện được tài liệu hóa cho API.</dd></div>
              <div><dt><code>chat_mode</code> · string</dt><dd><code>Pro</code> hoặc <code>Fast</code>; mặc định là <code>Fast</code> khi bỏ qua.</dd></div>
              <div><dt><code>duration</code> · integer</dt><dd>Chỉ nhận <code>5</code>, <code>10</code> hoặc <code>15</code> giây. Mặc định <code>15</code>; API không hỗ trợ tạo video 30 giây.</dd></div>
              <div><dt><code>ratio</code> · string</dt><dd>Tỷ lệ khung hình: <code>9:16</code>, <code>16:9</code>, <code>1:1</code>, <code>4:3</code> hoặc <code>3:4</code>.</dd></div>
              <div><dt><code>reference_images</code> · string[]</dt><dd>Tối đa 30 ảnh. Mỗi phần tử là URL HTTP(S) công khai, Data URI Base64 hoặc Base64 thuần.</dd></div>
            </dl>
            <h3>Ví dụ cURL</h3>
            <pre><code>{`curl -X POST "https://seedance.maivideo.top/v1/videos/generations" \\
  -H "Authorization: Bearer $SEEDANCE_API_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"model":"seedance-2.5","chat_mode":"Fast","prompt":"A cinematic shot of a red boat crossing a misty lake.","duration":10,"ratio":"16:9"}'`}</code></pre>
            <h3>Phản hồi thành công · HTTP 200</h3>
            <pre><code>{exampleTask}</code></pre>
          </section>

          <section id="batch" className="api-docs-section">
            <h2>Tạo nhiều video</h2>
            <p><code>POST /v1/videos/batches</code> nhận từ 1 đến 100 prompt. Các cấu hình model, duration, ratio và ảnh tham chiếu được dùng chung cho cả batch.</p>
            <div className="api-docs-endpoint"><span>POST</span><code>/v1/videos/batches</code></div>
            <pre><code>{`{
  "model": "seedance-2.5",
  "chat_mode": "Fast",
  "prompts": [
    "A red boat crossing a misty lake at sunrise.",
    "A lighthouse beam cutting through the night fog."
  ],
  "duration": 10,
  "ratio": "16:9"
}`}</code></pre>
            <p>Phản hồi có <code>batch_id</code>, phần <code>summary</code> và mảng <code>jobs</code>; lưu các ID trong <code>jobs</code> để theo dõi.</p>
          </section>

          <section id="muse" className="api-docs-section">
            <h2>Tạo ảnh và video Muse.ai</h2>
            <p>API Muse dùng lại các profile Chromium đã kết nối trong <strong>Tài khoản Seedance</strong>. Mặc định Gateway tự chia từng job cho profile Muse đang bật và có tải thấp; có thể truyền <code>account_email</code> nếu muốn ghim toàn bộ request vào một profile. Profile cần đăng nhập Muse và được bật trong cấu hình tài khoản.</p>
            <p>Endpoint <code>generations</code> nhận một chuỗi <code>prompt</code> và tạo đúng một tác vụ; xuống dòng bên trong chuỗi vẫn thuộc cùng prompt. Endpoint <code>batches</code> nhận mảng <code>prompts</code> từ 1 đến 100 phần tử, mỗi phần tử tạo một tác vụ. Ảnh và video có endpoint riêng:</p>
            <div className="api-docs-endpoint"><span>POST</span><code>/v1/muse/images/generations</code></div>
            <div className="api-docs-endpoint"><span>POST</span><code>/v1/muse/images/batches</code></div>
            <div className="api-docs-endpoint"><span>POST</span><code>/v1/muse/videos/generations</code></div>
            <div className="api-docs-endpoint"><span>POST</span><code>/v1/muse/videos/batches</code></div>
            <div id="muse-image" className="api-docs-subsection">
              <h3>Tạo một ảnh Muse</h3>
              <p>Gửi một <code>prompt</code> tới <code>POST /v1/muse/images/generations</code>. Có thể chọn tỷ lệ, gắn tối đa 30 ảnh tham chiếu bằng URL công khai hoặc Base64, hoặc chỉ định profile Muse qua <code>account_email</code>.</p>
              <pre><code>{[
                "curl -X POST \"https://seedance.maivideo.top/v1/muse/images/generations\" \\",
                "  -H \"Authorization: Bearer $SEEDANCE_API_KEY\" \\",
                "  -H \"Content-Type: application/json\" \\",
                "  -d '{\"prompt\":\"A glass greenhouse in a misty forest at sunrise.\",\"ratio\":\"1:1\",\"reference_images\":[\"https://example.com/greenhouse-reference.png\"]}'"
              ].join("\n")}</code></pre>
              <p>Gateway trả task ngay với <code>status=queued</code>. Lưu giá trị <code>id</code> rồi gọi <code>GET /v1/muse/jobs/{"{task_id}"}</code> để theo dõi.</p>
              <pre><code>{`{
  "id": "muse_…",
  "batch_id": "musebatch_…",
  "status": "queued",
  "media_type": "image",
  "prompt": "A glass greenhouse in a misty forest at sunrise.",
  "ratio": "1:1",
  "reference_count": 1,
  "result_url": null
}`}</code></pre>
            </div>
            <h3>Tạo nhiều ảnh Muse</h3>
            <p>Cấu hình dùng chung cho request đơn và batch:</p>
            <dl className="api-docs-fields">
              <div><dt><code>duration</code> · integer</dt><dd>Chỉ dùng với video: nhận <code>5</code>, <code>10</code> hoặc <code>15</code> giây; mặc định <code>10</code>. Các thời lượng khác bị từ chối.</dd></div>
              <div><dt><code>ratio</code> · string</dt><dd>Tỷ lệ dùng cho ảnh/video: <code>9:16</code> (mặc định), <code>16:9</code>, <code>1:1</code>, <code>4:3</code> hoặc <code>3:4</code>.</dd></div>
              <div><dt><code>reference_images</code> · string[]</dt><dd>Tối đa 30 ảnh qua URL HTTP(S) công khai, Data URI Base64 hoặc Base64 thuần. Studio hỗ trợ upload ảnh vào thư viện MaiVideo rồi tự gắn URL.</dd></div>
              <div><dt><code>reference_image_names</code> · string[]</dt><dd>Tối đa 30 tên ảnh theo đúng thứ tự trong <code>reference_images</code>, dùng để nhận diện ảnh khi đính kèm vào Muse.</dd></div>
              <div><dt><code>reference_image_mode</code> · string</dt><dd>Chỉ áp dụng cho video: <code>none</code> (mặc định) hoặc <code>sketch</code>. Trong Studio, <code>sketch</code> tạo ảnh chì bằng MaiVideo trước khi gửi ảnh tham chiếu vào Muse. Public API hiện chỉ hỗ trợ <code>none</code>; gửi <code>sketch</code> sẽ bị từ chối.</dd></div>
              <div><dt><code>character_color_description</code> · string</dt><dd>Mô tả màu nhân vật gốc, chỉ dùng trong Studio khi xử lý ảnh tham chiếu video bằng chế độ ảnh chì.</dd></div>
            </dl>
            <h3>Ví dụ tạo nhiều ảnh</h3>
            <pre><code>{[
              "curl -X POST \"https://seedance.maivideo.top/v1/muse/images/batches\" \\",
              "  -H \"Authorization: Bearer $SEEDANCE_API_KEY\" \\",
              "  -H \"Content-Type: application/json\" \\",
              "  -d '{\"prompts\":[\"A glass greenhouse in a misty forest at sunrise.\",\"A ceramic tea set on a quiet lakeside table.\"],\"ratio\":\"1:1\",\"reference_images\":[\"https://example.com/reference.png\"]}'"
            ].join("\n")}</code></pre>
            <p>Tạo ảnh Muse (<code>/v1/muse/images/generations</code> và <code>/v1/muse/images/batches</code>) <strong>không trừ credit MaiVideo</strong> và <strong>chỉ cần <code>Authorization: Bearer $SEEDANCE_API_KEY</code></strong> cả khi gửi lẫn khi poll.</p>
            <h3>Ví dụ tạo một video</h3>
            <pre><code>{[
              "curl -X POST \"https://seedance.maivideo.top/v1/muse/videos/generations\" \\",
              "  -H \"Authorization: Bearer $SEEDANCE_API_KEY\" \\",
              "  -H \"Content-Type: application/json\" \\",
              "  -d '{\"prompt\":\"A slow cinematic shot of a glass greenhouse in a misty forest.\",\"duration\":10,\"ratio\":\"16:9\",\"reference_images\":[\"https://example.com/reference.png\"]}'"
            ].join("\n")}</code></pre>
            <h3>Ví dụ tạo nhiều video</h3>
            <pre><code>{[
              "curl -X POST \"https://seedance.maivideo.top/v1/muse/videos/batches\" \\",
              "  -H \"Authorization: Bearer $SEEDANCE_API_KEY\" \\",
              "  -H \"Content-Type: application/json\" \\",
              "  -d '{\"prompts\":[\"A slow cinematic shot of a glass greenhouse in a misty forest.\",\"Lanterns drifting across a calm river at dusk.\"],\"duration\":10,\"ratio\":\"16:9\",\"reference_images\":[\"https://example.com/reference.png\"]}'"
            ].join("\n")}</code></pre>
            <p>Tạo video Muse (<code>/v1/muse/videos/generations</code> và <code>/v1/muse/videos/batches</code>) cũng <strong>không trừ credit MaiVideo</strong> và <strong>chỉ cần <code>Authorization: Bearer $SEEDANCE_API_KEY</code></strong>.</p>
            <p>Phản hồi tạo tác vụ có <code>id</code>, <code>batch_id</code>, <code>media_type</code> và <code>status=queued</code>. Theo dõi một tác vụ bằng <code>GET /v1/muse/jobs/{"{task_id}"}</code> hoặc toàn batch bằng <code>GET /v1/muse/batches/{"{batch_id}"}</code> với cùng API key. Task có thể trả <code>conversation_url</code> để mở đúng cuộc trò chuyện Muse; khi hoàn tất, <code>result_url</code> là đường dẫn media trên cùng API base URL.</p>
            <p><strong>Với ảnh:</strong> Gateway đặt <code>Tạo ảnh:</code> trước nội dung prompt, sau đó thêm hướng dẫn tỷ lệ như <code>Use a 1:1 aspect ratio.</code> và hướng dẫn ảnh tham chiếu nếu có.</p>
            <p><strong>Với video:</strong> Gateway thêm hướng dẫn tạo video, tỷ lệ và thời lượng đã chọn vào prompt; các giá trị lấy từ UI hoặc trường <code>ratio</code>, <code>duration</code> trong API. Ví dụ: <code>Tạo video tỉ lệ khung hình 9:16 với thời lượng 10s</code>. Sau khi tải, Gateway kiểm tra thời lượng và tỷ lệ file video trước khi báo hoàn tất.</p>
            <p>Việc tạo media chạy qua giao diện Muse trong Chromium của Gateway. Mỗi profile chỉ xử lý một ảnh hoặc video tại một thời điểm; tác vụ chờ trong hàng đợi khi profile đang bận. Gateway chạy tối đa 20 worker Muse song song trên các profile khác nhau. Chỉ chế độ ảnh chì cho ảnh tham chiếu video trong Studio mới dùng MaiVideo để xử lý ảnh tham chiếu; ảnh đầu ra tại <code>/muse-ai/tao-anh</code> vẫn do Muse hoặc Google Flow tạo. Thời gian và khả năng tạo còn phụ thuộc phiên đăng nhập, quyền tài khoản và giới hạn của Muse. Gateway không tự gửi lại tác vụ chưa xác định kết quả để tránh tạo trùng.</p>
          </section>

          <section id="flow" className="api-docs-section">
            <h2>Tạo ảnh và video Google Flow</h2>
            <div className="api-docs-callout">
              <strong>API công khai dùng API key trong Cài đặt</strong>
              <p>Lấy key tại <strong>Cài đặt → API cá nhân</strong> rồi gửi <code>Authorization: Bearer YOUR_API_KEY</code>. Cả tạo <strong>ảnh</strong> và tạo <strong>video</strong> Google Flow đều chỉ cần API key (không cần <code>X-MaiVideo-Auth-Token</code>, không trừ credit MaiVideo).</p>
            </div>
            <div className="api-docs-endpoint"><span>POST</span><code>/v1/flow/images/generations</code></div>
            <div className="api-docs-endpoint"><span>POST</span><code>/v1/flow/videos/generations</code></div>
            <p>Nếu bỏ <code>account_email</code>, Gateway tự chọn profile Google Flow đang bật và đã xác minh đăng nhập. Truyền email để ghim job vào profile cụ thể. Mỗi request tạo một job và một dự án Flow riêng.</p>

            <div className="api-docs-subsection">
              <h3>Tạo ảnh Flow</h3>
              <p>Mỗi request nhận đúng một prompt và tạo đúng một job ảnh. Muốn tạo nhiều ảnh, gửi request riêng cho từng prompt. Prompt tối đa 12.000 ký tự.</p>
              <dl className="api-docs-fields">
                <div><dt><code>prompt</code> · string · bắt buộc</dt><dd>Một prompt tạo một ảnh Flow.</dd></div>
                <div><dt><code>model</code> · string</dt><dd><code>flow-nano-banana-pro</code>, <code>flow-nano-banana-2-lite</code> hoặc <code>flow-nano-banana-2-1</code> (mặc định).</dd></div>
                <div><dt><code>ratio</code> · string</dt><dd>Mặc định <code>16:9</code>; API nhận <code>9:16</code>, <code>16:9</code>, <code>1:1</code>, <code>4:3</code> hoặc <code>3:4</code>.</dd></div>
                <div><dt><code>reference_images</code> · string[]</dt><dd>Tối đa 30 ảnh qua URL HTTP(S) công khai, Data URI Base64 hoặc Base64 thuần.</dd></div>
                <div><dt><code>reference_image_names</code> · string[]</dt><dd>Tối đa 30 tên ảnh theo đúng thứ tự trong <code>reference_images</code>.</dd></div>
                <div><dt><code>account_email</code> · string</dt><dd>Email profile Flow tùy chọn.</dd></div>
              </dl>
              <h3>Ví dụ cURL</h3>
              <pre><code>{[
                "curl -X POST \"https://seedance.maivideo.top/v1/flow/images/generations\" \\",
                "  -H \"Authorization: Bearer $SEEDANCE_API_KEY\" \\",
                "  -H \"Content-Type: application/json\" \\",
                "  -d '{\"prompt\":\"A glass greenhouse at sunrise.\",\"model\":\"flow-nano-banana-2-1\",\"ratio\":\"16:9\",\"reference_images\":[\"https://example.com/reference.png\"]}'"
              ].join("\n")}</code></pre>
              <p>Tạo ảnh Google Flow <strong>không trừ credit MaiVideo</strong> và <strong>chỉ cần <code>Authorization: Bearer $SEEDANCE_API_KEY</code></strong>. Phản hồi HTTP <code>202</code> trả về job đang chờ với <code>id</code> để poll bằng <code>GET /v1/flow/jobs/{"{task_id}"}</code>.</p>
            </div>

            <div className="api-docs-subsection">
              <h3>Tạo video Flow</h3>
              <p>Mỗi request tạo một video với model <code>flow-omni-1.2-flash</code>. Prompt tối đa 12.000 ký tự.</p>
              <dl className="api-docs-fields">
                <div><dt><code>prompt</code> · string · bắt buộc</dt><dd>Một prompt video.</dd></div>
                <div><dt><code>model</code> · string</dt><dd>Chỉ nhận <code>flow-omni-1.2-flash</code> (Omni 1.2 Flash).</dd></div>
                <div><dt><code>duration</code> · integer</dt><dd>Từ <code>5</code> đến <code>15</code> giây, bước 1 giây; mặc định <code>8</code>.</dd></div>
                <div><dt><code>resolution</code> · string</dt><dd>Chỉ nhận <code>720p</code>.</dd></div>
                <div><dt><code>ratio</code> · string</dt><dd>Mặc định <code>16:9</code>; API nhận <code>9:16</code>, <code>16:9</code>, <code>1:1</code>, <code>4:3</code> hoặc <code>3:4</code>.</dd></div>
                <div><dt><code>reference_images</code> · string[]</dt><dd>Tối đa 10 ảnh qua URL HTTP(S) công khai, Data URI Base64 hoặc Base64 thuần.</dd></div>
                <div><dt><code>reference_image_names</code> · string[]</dt><dd>Tối đa 10 tên ảnh theo thứ tự tương ứng với <code>reference_images</code>.</dd></div>
                <div><dt><code>reference_mode</code> · string</dt><dd><code>ingredients</code> (mặc định) chọn Ingredients/References; <code>frames</code> chọn Frames và yêu cầu đúng 2 ảnh tham chiếu theo thứ tự đã thêm.</dd></div>
                <div><dt><code>account_email</code> · string</dt><dd>Email profile Flow tùy chọn.</dd></div>
              </dl>
              <h3>Ví dụ cURL</h3>
              <pre><code>{[
                "curl -X POST \"https://seedance.maivideo.top/v1/flow/videos/generations\" \\",
                "  -H \"Authorization: Bearer $SEEDANCE_API_KEY\" \\",
                "  -H \"Content-Type: application/json\" \\",
                "  -d '{\"prompt\":\"A slow cinematic shot of a glass greenhouse in a misty forest.\",\"duration\":8,\"resolution\":\"720p\",\"ratio\":\"16:9\",\"reference_mode\":\"frames\",\"reference_images\":[\"https://example.com/first-frame.png\",\"https://example.com/last-frame.png\"]}'"
              ].join("\n")}</code></pre>
              <p>Tạo video Google Flow <strong>không trừ credit MaiVideo</strong> và <strong>chỉ cần <code>Authorization: Bearer $SEEDANCE_API_KEY</code></strong>. Phản hồi HTTP <code>202</code> trả về một job đang chờ với <code>id</code> để poll bằng <code>GET /v1/flow/jobs/{"{task_id}"}</code> (chỉ cần API key).</p>
              <p>Gateway tạo một dự án Flow riêng cho job, chọn chế độ video, rồi bấm <code>chrome_extension</code> cho Ingredients/References hoặc <code>crop_free</code> cho Frames theo <code>reference_mode</code>. Khi hoàn tất, lấy video từ <code>result_url</code>.</p>
              <p>Mỗi profile xử lý tối đa 5 job Flow cùng lúc. Video được tạo ở <code>720p</code>; Gateway tải bản <code>1080p</code> nếu có và kiểm tra file trước khi báo hoàn tất.</p>
            </div>

            <h3>Theo dõi job Flow</h3>
            <p>Dùng API key để poll job ảnh hoặc video. Job chỉ có thể được đọc bởi tài khoản tạo key:</p>
            <div className="api-docs-endpoint"><span>GET</span><code>/v1/flow/jobs/{"{task_id}"}</code></div>
            <p>Poll định kỳ đến khi <code>status</code> là <code>completed</code> hoặc <code>failed</code>; lấy kết quả từ <code>result_url</code>.</p>
            <div className="api-docs-callout">
              <strong>Dola Studio</strong>
              <p>Giao diện Studio tiếp tục dùng endpoint cùng hostname <code>/api/flow/...</code> với phiên đăng nhập MaiVideo. Ứng dụng tích hợp dùng API key gọi các endpoint <code>/v1/flow/...</code> ở trên.</p>
            </div>
          </section>
          <section id="polling" className="api-docs-section">
            <h2>Theo dõi trạng thái</h2>
            <p>Poll <code>GET /v1/videos/{"{task_id}"}</code> định kỳ. Các trạng thái thường gặp là <code>queued</code>, <code>submitting</code>, <code>processing</code>, <code>completed</code> và <code>failed</code>. Dừng poll khi task hoàn tất hoặc lỗi.</p>
            <div className="api-docs-endpoint"><span>GET</span><code>/v1/videos/{"{task_id}"}</code></div>
            <p>Khi hoàn tất, phản hồi có <code>video_url</code>. Khi lỗi, xem <code>error</code> và <code>failure_code</code>. Có thể xem tối đa 100 task mỗi request bằng <code>GET /v1/videos/status?ids=id1,id2</code> (ID phân cách bằng dấu phẩy).</p>
          </section>

          <section id="retry" className="api-docs-section">
            <h2>Thử lại task lỗi</h2>
            <p><code>POST /v1/videos/{"{task_id}"}/retry</code> chỉ áp dụng cho task <code>failed</code> mà key hiện tại được phép truy cập. Gateway đưa chính task đó trở lại hàng đợi và giữ nguyên ID logic.</p>
            <div className="api-docs-endpoint"><span>POST</span><code>/v1/videos/{"{task_id}"}/retry</code></div>
            <p>Body có thể bỏ trống. Nếu cần cập nhật ảnh tham chiếu, gửi <code>reference_images</code> trong JSON body.</p>
          </section>

          <section id="errors" className="api-docs-section">
            <h2>Lỗi thường gặp</h2>
            <dl className="api-docs-fields api-docs-errors">
              <div><dt><code>401</code> · Unauthorized</dt><dd>Thiếu API key hoặc API key không hợp lệ / đã bị thu hồi.</dd></div>
              <div><dt><code>403</code> · Forbidden</dt><dd>API key chưa gắn với tài khoản MaiVideo hoặc key không có quyền truy cập task.</dd></div>
              <div><dt><code>404</code> · Not Found</dt><dd>Không tìm thấy task trong phạm vi quyền của key.</dd></div>
              <div><dt><code>422</code> · Validation Error</dt><dd>Prompt, model, thời lượng, tỷ lệ hoặc URL ảnh không hợp lệ.</dd></div>
              <div><dt><code>429</code> · Rate Limited</dt><dd>Đã chạm quota API key, giới hạn hàng đợi hoặc hiện không còn profile khả dụng vì giới hạn provider.</dd></div>
              <div><dt><code>503</code> · Service Unavailable</dt><dd>Gateway/MaiVideo không phản hồi hoặc không có profile khả dụng cho luồng được chọn.</dd></div>
            </dl>
          </section>

          <footer className="api-docs-footer">
            <span>OpenAPI JSON công bố schema của cả API Flow dùng API key và các API media khác.</span>
            <a href="/openapi.json">Mở OpenAPI JSON →</a>
          </footer>
        </article>
      </div>
    </main>
  );
}
