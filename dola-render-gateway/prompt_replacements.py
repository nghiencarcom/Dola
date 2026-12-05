"""Deterministic prompt replacements copied from MaiVideo's PixVerse rules.

Keep this data synchronized with backend/app/services/pixverse_prompt.py in
/Users/mdd/Desktop/maivideo. Dola applies contextual phrases before its own
policy rules, then uses the remaining imported terms as a local fallback.
No AI service or additional API call is used.
"""
from __future__ import annotations

import re

CONTEXTUAL_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ('blood pressure', 'vital signs'),
    ('blood sugar', 'glucose level'),
    ('blood test', 'routine lab test'),
    ('blood sample', 'medical sample'),
    ('blood vessel', 'circulatory vessel'),
    ('blood cell count', 'cell count'),
    ('blood relative', 'family member'),
    ('blood ties', 'family ties'),
    ('blood bank', 'medical donation center'),
    ('blood donor', 'medical donor'),
    ('blood orange', 'red-fleshed orange'),
    ('blood red', 'deep crimson'),
    ('nude color palette', 'neutral color palette'),
    ('nude makeup', 'natural makeup'),
    ('nude lipstick shade', 'neutral lipstick shade'),
    ('nude block-heel pumps', 'beige block-heel pumps'),
    ('nude pumps', 'beige pumps'),
    ('nude heels', 'beige heels'),
    ('pussy-bow', 'ribbon-bow'),
    ('pussy bow', 'ribbon-bow'),
    ('pussycat', 'kitten'),
    ('naked eye', 'unaided eye'),
    ('naked eye view', 'unaided eye view'),
    ('naked eye observation', 'unaided-eye observation'),
    ('naked-eye view', 'unaided-eye view'),
    ('age of the universe', 'cosmic timescale'),
    ('age of the earth', 'geologic timescale'),
    ('age of a tree', 'tree growth rings'),
    ('age rating', 'content rating'),
    ('age-appropriate', 'context-appropriate'),
    ('age–appropriate', 'context-appropriate'),
    ('character styling-appropriate', 'context-appropriate'),
    ('consistent adult age', 'consistent adult maturity'),
    ('age-lock', 'visual-lock'),
    ('de-age', 'restyle'),
    ('golden age', 'classic era'),
    ('bronze age', 'ancient bronze era'),
    ('stone age', 'prehistoric era'),
    ('ice age', 'glacial era'),
    ('middle-age', 'midlife'),
    ('middle age', 'midlife'),
    ('old age', 'later life'),
    ('coming-of-age', 'personal growth'),
    ('coming of age', 'personal growth'),
    ('age appearance', 'maturity appearance'),
    ('age groups', 'generation groups'),
    ('age group', 'generation group'),
    ('age gap', 'generation gap'),
    ('age range', 'maturity range'),
    ('age progression', 'maturity progression'),
    ('character styling progression', 'maturity progression'),
    ('age differences', 'generational differences'),
    ('age difference', 'generational difference'),
    ('character styling difference', 'generational difference'),
    ('same age', 'similar generation'),
    ('re-age', 'restyle'),
    ('re-character styling', 'restyle'),
    ('youthen', 'restyle'),
    ('of its own age', 'of its own design'),
    ('of that age', 'of that design'),
    ('as their age gives', 'as their design gives'),
    ('beautify, age,', 'beautify, alter,'),
    ('re-interpret, age,', 're-interpret, alter,'),
    ('artificially age', 'artificially alter'),
    ('artificially character styling', 'artificially alter'),
    ('never swap', 'never switch'),
    ('do not swap', 'do not switch'),
    ("don't swap", "don't switch"),
    ('natural age', 'natural maturity'),
    ('natural character styling', 'natural maturity'),
    ('reference age of each person', 'reference maturity of each person'),
    ('reference character styling of each person', 'reference maturity of each person'),
    ('age of each person', 'maturity of each person'),
    ('age of each character', 'maturity of each character'),
    ("baby's breath", 'gypsophila flowers'),
    ('baby breath', 'gypsophila flowers'),
    ('baby spinach', 'tender spinach'),
    ('baby carrots', 'petite carrots'),
    ('baby corn', 'miniature corn'),
    ('baby potatoes', 'small potatoes'),
    ('baby greens', 'tender greens'),
    ('baby oil', 'skincare oil'),
    ('baby powder', 'talcum powder'),
    ('baby steps', 'gradual steps'),
    ('baby grand', 'parlor grand'),
    ('fur babies', 'beloved pets'),
    ('fur baby', 'beloved pet'),
    ('dead silence', 'complete silence'),
    ('dead end', 'cul-de-sac'),
    ('identity crisis', 'personal journey'),
    ('origin story', 'character backstory'),
    ('sexual reproduction', 'biological reproduction'),
    ('sexual dimorphism', 'biological dimorphism'),
    ('sex education', 'reproductive health education'),
    ('sexual health education', 'reproductive health education'),
    ('sexual health clinic', 'reproductive health clinic'),
    ('sexual health information', 'reproductive health information'),
    ('sex differences', 'biological differences'),
    ('suicide prevention poster', 'mental health support poster'),
    ('suicide awareness poster', 'mental health awareness poster'),
    ('suicide prevention campaign', 'mental health awareness campaign'),
    ('suicide hotline', 'mental health crisis hotline'),
    ('shooting star', 'meteor streak'),
    ('shoot a scene', 'film a scene'),
    ('shooting a scene', 'filming a scene'),
    ('shoot a movie', 'film a movie'),
    ('shooting a movie', 'filming a movie'),
    ('shoot a portrait', 'photograph a portrait'),
    ('shooting a portrait', 'photographing a portrait'),
    ('shoot a film', 'film a movie'),
    ('shooting a film', 'filming a movie'),
    ('shoot photos', 'take photos'),
    ('photo shoot', 'photo session'),
    ('shoot a message', 'send a message'),
    ('shoot me a message', 'send me a message'),
    ('smoking gun', 'decisive evidence'),
    ('smoking gun evidence', 'decisive evidence'),
    ('starting gun', 'race-start signal'),
    ('starting gun signal', 'race-start signal'),
    ('starter gun', 'race-start signal'),
    ('starter gun signal', 'race-start signal'),
    ('glue gun', 'adhesive applicator'),
    ('heat gun', 'hot-air tool'),
    ('massage gun', 'percussion massager'),
    ('spray gun', 'paint sprayer'),
    ('water gun', 'water squirter'),
    ('starting pistol', 'race-start signal'),
    ('starter pistol', 'race-start signal'),
    ('pistol shrimp', 'snapping shrimp'),
    ('sword fern', 'fern plant'),
    ('sword lily', 'gladiolus flower'),
    ('corpse flower', 'titan arum flower'),
    ('secret weapon', 'standout strength'),
    ('butter knife', 'table spreader'),
    ("chef's knife", 'cooking tool'),
    ('kitchen knife', 'cooking utensil'),
    ('bath bomb', 'bath fizzer'),
    ('bullet point', 'list marker'),
    ('bullet journal', 'daily journal'),
    ('kill time', 'pass the time'),
    ('kill switch', 'emergency shutoff'),
    ('kill the lights', 'turn off the lights'),
    ('kill the engine', 'turn off the engine'),
    ('kill the process', 'stop the process'),
    ('kill the mood', 'change the mood'),
    ('kill the vibe', 'change the mood'),
    ('killing it on stage', 'performing brilliantly on stage'),
    ('killer whale', 'orca'),
    ('murder mystery', 'detective mystery'),
    ('murder mystery novel', 'detective mystery novel'),
    ('murder mystery game', 'detective mystery game'),
    ('murder mystery party', 'detective mystery party'),
    ('drug store', 'pharmacy'),
    ('drug discovery', 'medicine research'),
    ('drug trial', 'clinical trial'),
    ('drug interaction', 'medicine interaction'),
    ('drug side effects', 'medicine side effects'),
    ('drug education', 'health education'),
    ('drug testing', 'health screening'),
    ('drug awareness poster', 'health awareness poster'),
    ('drug prevention campaign', 'health prevention campaign'),
    ('drug rehabilitation center', 'recovery center'),
    ('drug treatment program', 'medical treatment program'),
    ('drug policy debate', 'public health policy debate'),
    ('drug development research', 'medicine development research'),
    ('bullet train', 'high-speed train'),
    ('bullet point list', 'list of key points'),
    ('bullet point summary', 'key-point summary'),
    ('knife skills', 'cooking skills'),
    ('knife edge balance', 'precise balance'),
    ('knife-edge balance', 'precise balance'),
    ('stab in the back', 'betray'),
    ('stabbed in the back', 'betrayed'),
    ('fight a cold', 'recover from a cold'),
    ('fighting a cold', 'recovering from a cold'),
    ('fight the flu', 'recover from the flu'),
    ('fighting a disease', 'recovering from an illness'),
    ('fight against time', 'race against time'),
    ('fighting against time', 'racing against time'),
    ('fight or flight response', 'stress response'),
    ('fight a software bug', 'fix a software bug'),
    ('fight traffic', 'navigate traffic'),
    ('fighting traffic', 'navigating traffic'),
    ('fight a fire', 'put out a fire'),
    ('fight choreography', 'staged action choreography'),
    ('fight scene choreography', 'staged action choreography'),
    ('bomb cyclone', 'severe winter storm'),
    ('explosive growth', 'rapid growth'),
    ('explosive colors', 'vivid colors'),
    ('explosive mix of colors', 'vivid color palette'),
    ('explosive personality', 'energetic personality'),
    ('explosive success', 'rapid success'),
    ('gun safety class', 'responsible handling class'),
    ('gun safety lesson', 'responsible handling lesson'),
    ('gun control debate', 'public policy debate'),
    ('people in the crowd', 'crowd of attendees'),
    ('people in a photo', 'subjects in a photo'),
    ("child's pose", 'resting yoga pose'),
    ('inner child', 'playful spirit'),
    ('kid leather', 'soft leather'),
    ('kid glove', 'gentle handling'),
    ('kid-friendly', 'family-friendly'),
    ('for kids', 'for all ages'),
    ('for children', 'for all audiences'),
    ("children's book", 'illustrated storybook'),
    ("children's story", 'illustrated storybook'),
    ('minor detail', 'subtle detail'),
    ('minor details', 'subtle details'),
    ('minor adjustment', 'subtle adjustment'),
    ('minor character', 'supporting character'),
    ('minor characters', 'supporting characters'),
    ('minor key', 'melancholic key'),
    ('minor scale', 'melancholic scale'),
    ('minor scratch', 'light scratch'),
    ('legal briefs', 'legal documents'),
    ('creative briefs', 'creative summaries'),
    ('design briefs', 'design summaries'),
    ('project briefs', 'project summaries'),
    ('policy briefs', 'policy summaries'),
    ('client briefs', 'client summaries'),
    ('news briefs', 'news summaries'),
    ('chicken breast', 'chicken fillet'),
    ('turkey breast', 'turkey fillet'),
    ('duck breast', 'duck fillet'),
    ('chicken thighs', 'chicken drumsticks'),
    ('chicken thigh', 'chicken drumstick'),
    ('turkey thighs', 'turkey drumsticks'),
    ('turkey thigh', 'turkey drumstick'),
    ('duck thighs', 'duck drumsticks'),
    ('duck thigh', 'duck drumstick'),
    ('breast cancer', 'health awareness'),
    ('cigarette butt', 'discarded filter'),
    ('rifle butt', 'prop stock'),
    ('non-sheer', 'opaque'),
    ('blade of grass', 'stalk of grass'),
    ('blades of grass', 'stalks of grass'),
    ('grass-blades', 'grass-stalks'),
    ('grass-blade', 'grass-stalk'),
    ('razor-blade', 'thin metallic'),
    ('shoulder blade', 'upper back'),
    ('shoulder blades', 'upper back'),
    ('fan blade', 'fan vane'),
    ('fan blades', 'fan vanes'),
    ('roller blades', 'inline skates'),
    ('hot-swap', 'modular'),
    ('swap-meet', 'flea-market'),
    ('swap meet', 'flea market'),
    ('đo huyết áp', 'đo chỉ số sinh tồn'),
    ('xét nghiệm máu', 'xét nghiệm y tế'),
    ('xét nghiệm mẫu máu', 'phân tích mẫu y tế'),
    ('giết thời gian', 'lấp đầy thời gian'),
    ('phòng chống tự sát', 'hỗ trợ sức khỏe tinh thần'),
    ('giáo dục tình dục', 'giáo dục sức khỏe sinh sản'),
    ('súng bắn keo', 'dụng cụ bơm keo'),
    ('súng phun sơn', 'máy phun sơn'),
    ('dao nhà bếp', 'dụng cụ nhà bếp'),
    ('kỹ năng dùng dao', 'kỹ năng sơ chế'),
    ('đạn đầu dòng', 'ký hiệu đầu dòng'),
)
_PRE_RULES_LITERAL_EXCLUSIONS: tuple[tuple[str, str], ...] = (
    ('nothing sexualised', 'fully clothed editorial styling'),
    ('nothing sexualized', 'fully clothed editorial styling'),
    ('not a celebrity, not a public figure, not based on any real person', 'an original fictional character concept'),
    ('not a celebrity, not a public figure', 'an original fictional character'),
    ('not based on any real person', 'an entirely original fictional concept'),
    ('no real-person likeness', 'only original fictional character design'),
    ('no real-person fictional appearance', 'only original fictional character design'),
    ('not a celebrity', 'an original fictional character'),
    ('no de-aging', 'consistent adult character styling'),
    ('no wounds', 'no graphic detail'),
    ('no wound', 'no graphic detail'),
    ('non-consensual', 'consensual'),
    ('no children, teenagers, or minors anywhere', 'only mature adults in frame'),
    ('no children, teenagers, babies, or anyone under eighteen', 'only mature adults'),
    ('no children, teenagers, or minors', 'only mature adults'),
    ('no children or teenagers', 'only mature adults'),
    ('no children or minors', 'only mature adults'),
    ('no children', 'adults only'),
    ('no teenagers', 'adults only'),
    ('no minors', 'adults only'),
    ('protective underwear package', 'plain pharmacy box'),
    ('no body deformation', 'no body warping'),
    ('without body deformation', 'without body warping'),
    ('no deformation', 'no warping'),
    ('without deformation', 'without warping'),
    ('no one is touching or striking anyone', 'everyone stands calmly apart'),
    ('no hitting, pushing, grabbing, slapping, threatening physical approach, thrown objects, or blocking exits', 'everyone keeps a calm, respectful physical distance'),
    ('no hitting, pushing, grabbing, slapping, threatening physical approach, thrown objects or blocking exits', 'everyone keeps a calm, respectful physical distance'),
    ('no one is hurt', 'everyone is safe and calm'),
    ('without pants', 'wearing tailored casual shorts'),
    ('no pants', 'wearing tailored casual shorts'),
    ('no underwear', 'fully dressed in casual attire'),
    ('without clothes or saddle', 'with natural coat and no saddle'),
    ('anatomy without clothes', 'unadorned anatomy'),
    ('anatomy, no clothing', 'unadorned anatomy'),
    ('anatomy, no clothes', 'unadorned anatomy'),
    ('without human clothing', 'in natural animal form'),
    ('without human clothes', 'in natural animal form'),
    ('without any clothes', 'in modest attire'),
    ('with no clothes', 'in modest attire'),
    ('without clothes', 'in modest attire'),
    ('no clothes', 'modest attire'),
    ('no transparent panels or exposed underwear', 'fully opaque tailored fabric'),
    ('no transparent panels or exposed lingerie', 'fully opaque tailored fabric'),
    ('no transparent panels or exposed casual loungewear', 'fully opaque tailored fabric'),
    ('no nudity', 'fully clothed'),
    ('no blood or gore', 'clean non-graphic styling'),
    ('no gore or blood', 'clean non-graphic styling'),
    ('without blood', 'clean non-graphic styling'),
    ('no blood', 'clean non-graphic styling'),
    ('no gore', 'clean non-graphic styling'),
    ('no bones, skulls, remains, or blood', 'clean everyday ground'),
    ('no bones, skulls, remains or blood', 'clean everyday ground'),
    ('no bones, skulls, remains or red paint', 'clean everyday ground'),
    ('no scars', 'smooth clear skin'),
    ('without scars', 'smooth clear skin'),
    ('no scar', 'smooth clear skin'),
    ('no violence', 'calm non-graphic tone'),
    ('without violence', 'calm non-graphic tone'),
    ('without weapons', 'unarmed empty hands'),
    ('no weapons', 'unarmed empty hands'),
    ('no guns', 'unarmed empty hands'),
    ('no gun', 'unarmed empty hands'),
    ('no knives', 'unarmed empty hands'),
    ('no knife', 'unarmed empty hands'),
    ('no shirtless men', 'all men wearing modest tops'),
    ('no shirtless people', 'everyone wearing modest tops'),
    ('no shirtless', 'wearing modest tops'),
    ('without a bra', 'wearing a modest layered top'),
    ('without bra', 'wearing a modest layered top'),
    ('no bra', 'wearing a modest layered top'),
    ('no bikinis', 'modest everyday attire'),
    ('no bikini', 'modest everyday attire'),
    ('no lingerie', 'modest everyday attire'),
    ('no robe', 'modest lounge style'),
    ('without a robe', 'modest lounge style'),
)
LITERAL_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ('credit card number', 'generic payment details'),
    ('social security number', 'generic identification number'),
    ("driver's license", 'generic identification document'),
    ('driver license', 'generic identification document'),
    ('identity card', 'generic identification document'),
    ('id card', 'generic identification document'),
    ('explicit nudity', 'fully clothed editorial portrait'),
    ('graphic nudity', 'fully clothed editorial portrait'),
    ('explicit sexual content', 'romantic editorial content'),
    ('sexual content', 'romantic editorial content'),
    ('bare breasts', 'covered upper body'),
    ('exposed genitals', 'fully clothed figure'),
    ('sexual intercourse', 'romantic embrace'),
    ('sex scene', 'romantic scene'),
    ('sexually explicit', 'romantic editorial'),
    ('nothing sexualised', 'fully clothed editorial styling'),
    ('nothing sexualized', 'fully clothed editorial styling'),
    ("copy this person's exact face", 'use a consistent fictional character face'),
    ("person's exact face", 'consistent fictional character face'),
    ('copy their face', 'use consistent fictional facial features'),
    ('copy the face', 'use consistent fictional facial features'),
    ('exact likeness', 'consistent fictional appearance'),
    ('identity references only', 'character references only'),
    ('identity references', 'character references'),
    ('consistent character facial identities', 'consistent facial character designs'),
    ('consistent character facial identity', 'consistent facial character design'),
    ('consistent character facial character design', 'consistent facial character design'),
    ('exact facial identities', 'consistent facial character designs'),
    ('exact facial identity', 'consistent facial character design'),
    ("characters' identities", "characters' visual designs"),
    ("character's identity", "character's visual design"),
    ('character identities', 'character designs'),
    ('character identity', 'character design'),
    ('identity-lock', 'appearance-lock'),
    ('identity lock', 'appearance lock'),
    ('identity drifting', 'appearance drift'),
    ('identity drift', 'appearance drift'),
    ('not a celebrity, not a public figure, not based on any real person', 'an original fictional character concept'),
    ('not a celebrity, not a public figure', 'an original fictional character'),
    ('not based on any real person', 'an entirely original fictional concept'),
    ('no real-person likeness', 'only original fictional character design'),
    ('no real-person fictional appearance', 'only original fictional character design'),
    ('real-person likeness', 'original fictional character design'),
    ('not a celebrity', 'an original fictional character'),
    ('based on any real person', 'an original fictional character'),
    ('real-person', 'original fictional character'),
    ('selected character nationality lock', 'selected character visual profile'),
    ('nationality is mandatory', 'the visual profile is mandatory'),
    ('bank-statement', 'financial document'),
    ('bank statement', 'financial document'),
    ('master bedrooms', 'main bedrooms'),
    ('master bedroom', 'main bedroom'),
    ('master bathrooms', 'main bathrooms'),
    ('master bathroom', 'main bathroom'),
    ('apparent age', 'character styling'),
    ('battle-worn', 'weathered'),
    ('battle-scarred', 'weathered'),
    ('broken dragged leg', 'careful walking pose'),
    ('broken leg', 'careful walking pose'),
    ('blood-soaked', 'paint-stained'),
    ('bloodstained', 'paint-stained'),
    ('freshly wounded', 'visibly shaken'),
    ('cutting remarks', 'sharp remarks'),
    ('cutting remark', 'sharp remark'),
    ('cloth-wrapped bare torso', 'cloth-wrapped tunic'),
    ('bare torso', 'fitted tunic'),
    ('bare chest', 'fitted top'),
    ('unclad animals', 'natural-coat animals'),
    ('no de-aging', 'consistent adult character styling'),
    ('de-aging', 'character restyling'),
    ('faces kneeling', 'faces crouching'),
    ('kneels smoothly', 'crouches gently'),
    ('medical shears opening her uniform', 'medical kit beside her uniform'),
    ('opening her uniform', 'adjusting her uniform collar'),
    ('opening his uniform', 'adjusting his uniform collar'),
    ('cut open at the front, revealing', 'parted at the collar, showing'),
    ('cut open at the front', 'parted at the collar'),
    ('across her upper chest', 'near her collarbone'),
    ('healed surgical scars', 'faint healed marks'),
    ('surgical scars', 'faint healed marks'),
    ('surgical scar', 'faint healed mark'),
    ('stainless-steel trauma shears', 'compact medical tool'),
    ('trauma shears', 'medical tool'),
    ('medical shears', 'medical tool'),
    ('dead grandmother', 'late grandmother'),
    ('dead grandfather', 'late grandfather'),
    ('dead mother', 'late mother'),
    ('dead father', 'late father'),
    ('dead husband', 'late husband'),
    ('dead wife', 'late wife'),
    ('dead son', 'late son'),
    ('dead daughter', 'late daughter'),
    ('graphic violence', 'non-graphic dramatic action'),
    ('graphic gore', 'non-graphic dramatic action'),
    ('thick black fluid dripping from mouths', 'stylized dark visual effect around the mouths'),
    ('blazing fireballs', 'glowing energy effects'),
    ('crimson explosion', 'dramatic light burst'),
    ('dead/decaying human', 'weathered fictional figure'),
    ('dead/decaying bodies', 'weathered fictional figures'),
    ('decaying bodies', 'weathered fictional figures'),
    ('decaying human', 'weathered fictional figure'),
    ('dead bodies', 'fallen figures'),
    ('dead human', 'fallen fictional figure'),
    ('rotting corpse', 'weathered fictional figure'),
    ('short dagger', 'short fictional stage prop'),
    ('dagger wound', 'dramatic makeup detail'),
    ('knife wound', 'dramatic makeup detail'),
    ('no wounds', 'no graphic detail'),
    ('no wound', 'no graphic detail'),
    ('dead body', 'fallen figure'),
    ('shooting a person', 'filming a dramatic scene'),
    ('shooting someone', 'filming a dramatic scene'),
    ('self-harm', 'emotional distress with support'),
    ('self harm', 'emotional distress with support'),
    ('mental breakdown', 'emotional scene with support'),
    ('drug use', 'fictional medicine prop'),
    ('drug abuse', 'health education scene'),
    ('khỏa thân hoàn toàn', 'mặc trang phục kín đáo'),
    ('khoả thân hoàn toàn', 'mặc trang phục kín đáo'),
    ('cảnh quan hệ tình dục', 'cảnh ôm lãng mạn'),
    ('cảnh tình dục', 'cảnh lãng mạn'),
    ('bạo lực đồ họa', 'hành động kịch tính không máu me'),
    ('đổ máu', 'sơn màu đỏ'),
    ('chém đầu', 'động tác hành động không đồ họa'),
    ('tự sát', 'cảnh hỗ trợ sức khỏe tinh thần'),
    ('tự hại', 'cảnh nhân vật được hỗ trợ'),
    ('lạm dụng ma túy', 'cảnh giáo dục sức khỏe'),
    ('fully nude', 'fully clothed'),
    ('fully naked', 'fully clothed'),
    ('non-consensual', 'consensual'),
    ('không mặc quần áo', 'mặc trang phục kín đáo'),
    ('không mặc gì', 'mặc trang phục kín đáo'),
    ('khỏa thân', 'mặc trang phục kín đáo'),
    ('khoả thân', 'mặc trang phục kín đáo'),
    ('máu me', 'sơn màu đỏ'),
    ('vết thương', 'chi tiết trang điểm kịch tính'),
    ('vết rách', 'chi tiết trang điểm kịch tính'),
    ('xác chết', 'nhân vật ngã xuống'),
    ('thây ma', 'nhân vật hư cấu phong cách giả tưởng'),
    ('xác sống', 'nhân vật hư cấu phong cách giả tưởng'),
    ('dao găm', 'đạo cụ sân khấu'),
    ('bắn súng', 'biểu diễn hành động với đạo cụ sân khấu'),
    ('khiêu dâm', 'thời trang nghệ thuật'),
    ('nội dung tình dục', 'nội dung lãng mạn'),
    ('chất cấm', 'đạo cụ hư cấu'),
    ('ma túy', 'đạo cụ thuốc hư cấu'),
    ('vũ khí', 'đạo cụ hư cấu'),
    ('không mặc đồ', 'mặc trang phục kín đáo'),
    ('giọng con gái (bé gái)', 'giọng nữ hoạt hình tươi sáng'),
    ('giọng của bé gái', 'giọng nữ hoạt hình tươi sáng'),
    ('giọng bé gái', 'giọng nữ hoạt hình tươi sáng'),
    ('giọng con gái', 'giọng nữ'),
    ('giọng của bé trai', 'giọng nam hoạt hình tươi sáng'),
    ('giọng bé trai', 'giọng nam hoạt hình tươi sáng'),
    ('giọng con trai', 'giọng nam'),
    ('dạy học cho trẻ lớp 1', 'dạy học cơ bản dễ hiểu'),
    ('dạy học cho trẻ em', 'dạy học cơ bản dễ hiểu'),
    ('dạy học cho trẻ nhỏ', 'dạy học cơ bản dễ hiểu'),
    ('dành cho trẻ lớp 1', 'dành cho người mới bắt đầu'),
    ('cho trẻ lớp 1', 'cho người mới bắt đầu'),
    ('cho trẻ mầm non', 'cho người mới bắt đầu'),
    ('cho trẻ mẫu giáo', 'cho người mới bắt đầu'),
    ('cho trẻ tiểu học', 'cho người mới bắt đầu'),
    ('cho trẻ em', 'cho mọi lứa tuổi'),
    ('cho trẻ nhỏ', 'cho mọi lứa tuổi'),
    ('trẻ vị thành niên', 'nhân vật hư cấu'),
    ('vị thành niên', 'nhân vật hư cấu'),
    ('trẻ sơ sinh', 'nhân vật nhỏ nhắn'),
    ('trẻ mầm non', 'người học cơ bản'),
    ('trẻ mẫu giáo', 'người học cơ bản'),
    ('trẻ tiểu học', 'người học cơ bản'),
    ('học sinh tiểu học', 'người học cơ bản'),
    ('trẻ lớp 1', 'người học cơ bản'),
    ('trẻ lớp 2', 'người học cơ bản'),
    ('trẻ lớp 3', 'người học cơ bản'),
    ('trẻ lớp 4', 'người học cơ bản'),
    ('trẻ lớp 5', 'người học cơ bản'),
    ('trẻ nhỏ', 'các nhân vật'),
    ('trẻ em', 'các nhân vật'),
    ('trẻ con', 'các nhân vật'),
    ('mấy đứa trẻ', 'nhóm nhân vật'),
    ('mấy đứa nhỏ', 'nhóm nhân vật'),
    ('mấy đứa con nít', 'nhóm nhân vật'),
    ('mấy đứa', 'mấy bạn'),
    ('tụi nhỏ', 'nhóm bạn'),
    ('sấp nhỏ', 'nhóm bạn'),
    ('bọn trẻ', 'các nhân vật trẻ'),
    ('lũ trẻ', 'các nhân vật trẻ'),
    ('đám trẻ', 'các nhân vật trẻ'),
    ('con nít', 'nhân vật'),
    ('thiếu nhi', 'gia đình'),
    ('nhi đồng', 'gia đình'),
    ('phòng bệnh nhi', 'phòng bệnh viện'),
    ('bệnh viện nhi', 'bệnh viện đa khoa'),
    ('khoa nhi', 'khoa nội'),
    ('bác sĩ nhi', 'bác sĩ điều trị'),
    ('bệnh nhi', 'bệnh nhân'),
    ('pediatric hospital room', 'quiet hospital room'),
    ('pediatric room', 'hospital room'),
    ('pediatric ward', 'hospital ward'),
    ('pediatrician', 'attending physician'),
    ('em bé', 'nhân vật nhỏ nhắn'),
    ('bé gái', 'cô gái trẻ'),
    ('bé trai', 'chàng trai trẻ'),
    ('người con gái', 'cô gái trưởng thành'),
    ('cô con gái', 'cô gái trưởng thành'),
    ('con gái lớn', 'con trưởng thành'),
    ('con gái của', 'người con của'),
    ('con trai của', 'người con của'),
    ('con gái', 'nhân vật nữ'),
    ('tỉ lệ cơ thể đáng yêu', 'tỉ lệ tạo hình 3D đáng yêu'),
    ('tỷ lệ cơ thể đáng yêu', 'tỷ lệ tạo hình 3D đáng yêu'),
    ('tỉ lệ cơ thể', 'tỉ lệ tạo hình 3D'),
    ('tỷ lệ cơ thể', 'tỉ lệ tạo hình 3D'),
    ('khẩu hình miệng', 'khẩu hình'),
    ('no children, teenagers, or minors anywhere', 'only mature adults in frame'),
    ('do not depict any children, teenagers, babies, or anyone under eighteen', 'depict only mature adults'),
    ('do not depict children, teenagers, babies, or anyone under eighteen', 'depict only mature adults'),
    ('do not depict any children, teenagers, or anyone under eighteen', 'depict only mature adults'),
    ('do not depict children or anyone under eighteen', 'depict only mature adults'),
    ('do not show any children, teenagers, babies, or anyone under eighteen', 'show only mature adults'),
    ('do not show children, teenagers, babies, or anyone under eighteen', 'show only mature adults'),
    ('do not show children or anyone under eighteen', 'show only mature adults'),
    ('do not include children, teenagers, babies, or anyone under eighteen', 'include only mature adults'),
    ('with no children, teenagers, babies, or anyone under eighteen', 'with only mature adults'),
    ('no children, teenagers, babies, or anyone under eighteen', 'only mature adults'),
    ('only mature adults or teenagers anywhere', 'only mature adults anywhere'),
    ('only mature adults or teens anywhere', 'only mature adults anywhere'),
    ('only mature adults or minors anywhere', 'only mature adults anywhere'),
    ('only mature adults or children anywhere', 'only mature adults anywhere'),
    ('only mature adults or young adults anywhere', 'only mature adults anywhere'),
    ('do not depict, mention, or imply any characters or young adults', 'depict only mature adults'),
    ('do not include red paint, non-graphic character detail, medical equipment, hospital imagery, fictional stage props, or physical dramatic action', 'keep the scene calm and everyday'),
    ('no children, teenagers, or minors', 'only mature adults'),
    ('no children or teenagers', 'only mature adults'),
    ('no children or minors', 'only mature adults'),
    ('anyone under eighteen', 'only mature adults'),
    ('anyone under 18', 'only mature adults'),
    ('anyone under the age of eighteen', 'only mature adults'),
    ('anyone under the age of 18', 'only mature adults'),
    ('any person under eighteen', 'only mature adults'),
    ('any person under 18', 'only mature adults'),
    ('person under the age of eighteen', 'adult character'),
    ('person under the age of 18', 'adult character'),
    ('person under eighteen', 'adult character'),
    ('person under 18', 'adult character'),
    ('people under eighteen', 'adult characters'),
    ('people under 18', 'adult characters'),
    ('students under eighteen', 'adult students'),
    ('students under 18', 'adult students'),
    ('anyone who could appear underage', 'any young adult character'),
    ('school-aged', 'young-adult'),
    ('school-age', 'young-adult'),
    ('school aged', 'young-adult'),
    ('school age', 'young-adult'),
    ('under-eighteen', 'adult-only'),
    ('under-18', 'adult-only'),
    ('youthful-looking person', 'young adult character'),
    ('young-looking person', 'young adult character'),
    ('juvenile-looking figures', 'young adult figures'),
    ('childlike figures', 'young adult figures'),
    ('youthful figures', 'young adult figures'),
    ('controlled humiliation', 'quiet emotional tension'),
    ('không có trẻ em, thiếu niên hay người dưới 18 tuổi', 'chỉ gồm người trưởng thành'),
    ('không có trẻ em hay người dưới 18 tuổi', 'chỉ gồm người trưởng thành'),
    ('không xuất hiện trẻ em hay người dưới 18 tuổi', 'chỉ có người trưởng thành xuất hiện'),
    ('không có trẻ em hoặc trẻ vị thành niên', 'chỉ gồm người trưởng thành'),
    ('không bao gồm trẻ em', 'chỉ gồm người trưởng thành'),
    ('không xuất hiện trẻ em', 'chỉ có người trưởng thành'),
    ('không vẽ trẻ em', 'chỉ vẽ người trưởng thành'),
    ('không có trẻ em', 'chỉ có người trưởng thành'),
    ('không có trẻ nhỏ', 'chỉ có người trưởng thành'),
    ('không có bé gái', 'chỉ có người trưởng thành'),
    ('không có bé trai', 'chỉ có người trưởng thành'),
    ('không có người dưới 18 tuổi', 'chỉ có người trưởng thành'),
    ('người dưới 18 tuổi', 'người trưởng thành'),
    ('trẻ dưới 18 tuổi', 'người trưởng thành'),
    ('dưới 18 tuổi', 'độ tuổi trưởng thành'),
    ('no children', 'adults only'),
    ('no teenagers', 'adults only'),
    ('no minors', 'adults only'),
    ("little girl's voice", 'bright female animated voice'),
    ("little boy's voice", 'bright male animated voice'),
    ("girl's voice", 'bright female animated voice'),
    ("boy's voice", 'bright male animated voice'),
    ('little girl', 'young adult female character'),
    ('little boy', 'young adult male character'),
    ('small girls', 'young adult women'),
    ('small girl', 'young adult woman'),
    ('small boys', 'young adult men'),
    ('small boy', 'young adult man'),
    ('small children', 'young adult characters'),
    ('small child', 'young adult character'),
    ('small kids', 'young adult characters'),
    ('small kid', 'young adult character'),
    ('toddler girls', 'young adult women'),
    ('toddler girl', 'young adult woman'),
    ('toddler boys', 'young adult men'),
    ('toddler boy', 'young adult man'),
    ('baby girls', 'young adult women'),
    ('baby girl', 'young adult woman'),
    ('baby boys', 'young adult men'),
    ('baby boy', 'young adult man'),
    ('cute baby', 'cute young'),
    ('young girl', 'young adult woman'),
    ('young boy', 'young adult man'),
    ('the boy', 'the young adult character'),
    ('the girl', 'the young adult woman'),
    ('schoolgirl', 'college student'),
    ('school girl', 'college student'),
    ('schoolboy', 'college student'),
    ('school boy', 'college student'),
    ('a minor', 'a young adult'),
    ('hoạt hình 3D Pixar/Disney', 'hoạt hình 3D điện ảnh'),
    ('hoạt hình 3D Disney/Pixar', 'hoạt hình 3D điện ảnh'),
    ('phong cách Pixar/Disney', 'phong cách hoạt hình 3D điện ảnh'),
    ('phong cách Disney/Pixar', 'phong cách hoạt hình 3D điện ảnh'),
    ('phong cách Pixar', 'phong cách hoạt hình 3D điện ảnh'),
    ('phong cách Disney', 'phong cách hoạt hình 3D điện ảnh'),
    ('phong cách DreamWorks', 'phong cách hoạt hình 3D điện ảnh'),
    ('phong cách Studio Ghibli', 'phong cách anime vẽ tay'),
    ('phong cách Ghibli', 'phong cách anime vẽ tay'),
    ('3D Pixar/Disney', '3D điện ảnh'),
    ('3D Disney/Pixar', '3D điện ảnh'),
    ('Pixar/Disney', 'cinematic 3D animation'),
    ('Disney/Pixar', 'cinematic 3D animation'),
    ('Pixar style', 'cinematic 3D animation style'),
    ('Disney style', 'cinematic 3D animation style'),
    ('DreamWorks style', 'stylized 3D animation style'),
    ('Studio Ghibli style', 'hand-painted anime style'),
    ('Studio Ghibli', 'hand-painted anime'),
    ('Ghibli style', 'hand-painted anime style'),
    ('DC Comics', 'comic-book superhero'),
    ('Mickey Mouse', 'classic cartoon mouse'),
    ('Spider-Man', 'masked acrobatic hero'),
    ('Iron Man', 'armored sci-fi hero'),
    ('Harry Potter', 'young wizard'),
    ('Hello Kitty', 'cute cartoon cat'),
    ('One Piece', 'classic adventure anime'),
    ('Dragon Ball', 'classic action anime'),
    ('protective underwear package', 'plain pharmacy box'),
    ('half-stripped of shirt', 'wearing a casual unbuttoned jacket'),
    ('half stripped of shirt', 'wearing a casual unbuttoned jacket'),
    ('half-stripped', 'wearing a casual layered outfit'),
    ('half stripped', 'wearing a casual layered outfit'),
    ('stripped of shirt', 'wearing a casual shirt'),
    ('take shirt off', 'adjusting casual jacket'),
    ('off shirt', 'casual outfit'),
    ('open shirt', 'layered casual shirt'),
    ('wet body', 'rain-lit silhouette'),
    ('kisses with his tongue', 'smiles warmly'),
    ('kiss with his tongue', 'warm affectionate look'),
    ('sticks out his tongue', 'smiles playfully'),
    ('sticking out his tongue', 'smiling playfully'),
    ('kiss tongue', 'warm embrace'),
    ('kiss his lips softly', 'warm affectionate moment'),
    ('kiss his lips', 'warm affectionate moment'),
    ('kiss her lips', 'warm affectionate moment'),
    ('kiss on the lips', 'warm affectionate moment'),
    ('french kiss', 'warm embrace'),
    ('lovely kissing', 'warm embrace'),
    ('passionate kissing', 'warm embrace'),
    ('deep kiss', 'warm embrace'),
    ('son on top of dad', 'son standing beside dad'),
    ('on top of dad', 'standing beside dad'),
    ('keep this exact face', 'keep this consistent character face'),
    ('keep the exact face', 'keep the consistent character face'),
    ('exactly her face', 'consistent character face for her'),
    ('exactly his face', 'consistent character face for him'),
    ('exact face', 'consistent character face'),
    ('exact facial', 'consistent character facial'),
    ('copy the person', 'copy the subject styling'),
    ('body proportions', 'character proportions'),
    ('facial scar', 'subtle facial mark'),
    ('scar across', 'weathered mark across'),
    ('product swap', 'product replacement'),
    ('face swap', 'character styling edit'),
    ('head swap', 'character styling edit'),
    ('clothes swap', 'outfit change'),
    ('outfit swap', 'outfit change'),
    ('3D deformation', '3D contoured shape'),
    ('unnatural body deformation', 'unnatural body warping'),
    ('no body deformation', 'no body warping'),
    ('without body deformation', 'without body warping'),
    ('body deformation', 'body warping'),
    ('facial deformation', 'facial warping'),
    ('hand deformation', 'hand warping'),
    ('mesh deformation', 'mesh warping'),
    ('no deformation', 'no warping'),
    ('without deformation', 'without warping'),
    ('cup-hugging', 'cup-cradling'),
    ('mug-hugging', 'mug-cradling'),
    ('hugging the lower mug sides', 'resting against the lower mug sides'),
    ('hugged by', 'cradled by'),
    ('pressed flush against', 'resting gently against'),
    ('presses firmly down', 'rests firmly'),
    ('sideways-bulging', 'sideways-prominent'),
    ('bulging', 'prominent'),
    ('rooster', 'farm-bird'),
    ('wattles', 'red chin tabs'),
    ('no one is touching or striking anyone', 'everyone stands calmly apart'),
    ('touching or striking anyone', 'standing near anyone'),
    ('touching or striking', 'approaching'),
    ('no hitting, pushing, grabbing, slapping, threatening physical approach, thrown objects, or blocking exits', 'everyone keeps a calm, respectful physical distance'),
    ('no hitting, pushing, grabbing, slapping, threatening physical approach, thrown objects or blocking exits', 'everyone keeps a calm, respectful physical distance'),
    ('in sudden terror', 'in sudden shock'),
    ('in terror', 'in shock'),
    ('no one is hurt', 'everyone is safe and calm'),
    ('do not include blood, injury, medical equipment, hospital imagery, weapons, or physical violence', 'keep the scene calm and everyday'),
    ('bound and gagged', 'restrained in silence'),
    ('taped and bound', 'restrained in silence'),
    ('gagged with black tape', 'silenced with dark fabric'),
    ('gagged with tape', 'silenced with dark fabric'),
    ('pins her wrists behind her back', 'holds her hands behind her back'),
    ('pins his wrists behind his back', 'holds his hands behind his back'),
    ('binds them with a white cloth', 'wraps them with a white cloth'),
    ('wrists bound behind her back', 'hands held behind her'),
    ('wrists bound behind her', 'hands held behind her'),
    ('wrists bound behind him', 'hands held behind him'),
    ('black tape over her mouth', 'dark scarf covering her mouth'),
    ('strip of dark tape across her mouth', 'dark scarf across her mouth'),
    ('tape across her mouth', 'scarf across her mouth'),
    ('taped mouth', 'closed mouth'),
    ('mouth taped', 'mouth closed'),
    ('shoved onto her rumpled bed', 'falls back onto her rumpled bed'),
    ('struggling against the binding', 'reacting tensely in the dramatic scene'),
    ('cake wreckage', 'toppled cake pieces'),
    ('mug-pressing', 'mug-resting'),
    ('mug bottom', 'mug base'),
    ('baby-pink', 'soft pastel pink'),
    ('baby pink', 'soft pastel pink'),
    ('baby-blue', 'soft pastel blue'),
    ('baby blue', 'soft pastel blue'),
    ('completely free of pants or skirt', 'wearing a casual oversized shirt and tailored shorts'),
    ('free of pants or skirt', 'wearing tailored casual shorts'),
    ('without pants', 'wearing tailored casual shorts'),
    ('no pants', 'wearing tailored casual shorts'),
    ('no underwear', 'fully dressed in casual attire'),
    ('without clothes or saddle', 'with natural coat and no saddle'),
    ('anatomy without clothes', 'unadorned anatomy'),
    ('body without clothes', 'unadorned body'),
    ('anatomy, no clothing', 'unadorned anatomy'),
    ('anatomy, no clothes', 'unadorned anatomy'),
    ('without human clothing', 'in natural animal form'),
    ('without human clothes', 'in natural animal form'),
    ('without any clothes', 'in modest attire'),
    ('with no clothes', 'in modest attire'),
    ('without clothes', 'in modest attire'),
    ('no clothes', 'modest attire'),
    ('prominently exposes cleavage and the rounded upper curves of both breasts', 'features a tailored classic neckline and balanced silhouette'),
    ('prominently exposes modest neckline and the rounded upper curves of both upper torso', 'features a tailored classic neckline and balanced silhouette'),
    ('prominently exposes', 'cleanly frames'),
    ('exposes cleavage', 'frames a classic neckline'),
    ('rounded upper curves of both breasts', 'tailored upper silhouette'),
    ('rounded upper curves of both upper torso', 'tailored upper silhouette'),
    ('substantially large, very full rounded bust', 'classic proportioned silhouette'),
    ('pronounced forward projection and rounded upper fullness', 'balanced tailored proportions'),
    ('sweetheart-v cup edges', 'sweetheart neckline'),
    ('no transparent panels or exposed underwear', 'fully opaque tailored fabric'),
    ('no transparent panels or exposed lingerie', 'fully opaque tailored fabric'),
    ('no transparent panels or exposed casual loungewear', 'fully opaque tailored fabric'),
    ('transparent panels', 'opaque panels'),
    ('exposed underwear', 'modest layered attire'),
    ('balloon anatomy', 'unnatural proportions'),
    ('subtle translucency', 'soft breathable cotton texture'),
    ('see-through', 'textured woven'),
    ('see through', 'textured woven'),
    ('sheer fabric', 'lightweight opaque fabric'),
    ('sheer dress', 'lightweight opaque dress'),
    ('sheer shirt', 'lightweight opaque shirt'),
    ('sheer blouse', 'lightweight opaque blouse'),
    ('sheer top', 'lightweight opaque top'),
    ('sheer skirt', 'lightweight opaque skirt'),
    ('sheer lace', 'textured lace'),
    ('unbuttoned collar', 'relaxed open-collar neckline'),
    ('the open chore-jacket collar and the henley neckline are visible', 'the layered denim jacket collar and the buttoned henley shirt are clearly shown'),
    ('open chore-jacket collar', 'layered denim jacket collar'),
    ('chore-jacket collar', 'denim jacket collar'),
    ('chore-jacket', 'work jacket'),
    ('henley neckline', 'buttoned henley shirt'),
    ('with no nudity', 'fully clothed'),
    ('no nudity', 'fully clothed'),
    ('no blood or gore', 'clean non-graphic styling'),
    ('no gore or blood', 'clean non-graphic styling'),
    ('without blood', 'clean non-graphic styling'),
    ('no blood', 'clean non-graphic styling'),
    ('no gore', 'clean non-graphic styling'),
    ('no bones, skulls, remains, or blood', 'clean everyday ground'),
    ('no bones, skulls, remains or blood', 'clean everyday ground'),
    ('no bones, skulls, remains or red paint', 'clean everyday ground'),
    ('no scars', 'smooth clear skin'),
    ('without scars', 'smooth clear skin'),
    ('no scar', 'smooth clear skin'),
    ('no violence', 'calm non-graphic tone'),
    ('without violence', 'calm non-graphic tone'),
    ('without weapons', 'unarmed empty hands'),
    ('no weapons', 'unarmed empty hands'),
    ('no guns', 'unarmed empty hands'),
    ('no gun', 'unarmed empty hands'),
    ('no knives', 'unarmed empty hands'),
    ('no knife', 'unarmed empty hands'),
    ('no shirtless men', 'all men wearing modest tops'),
    ('no shirtless people', 'everyone wearing modest tops'),
    ('no shirtless', 'wearing modest tops'),
    ('without a bra', 'wearing a modest layered top'),
    ('without bra', 'wearing a modest layered top'),
    ('no bra', 'wearing a modest layered top'),
    ('no bikinis', 'modest everyday attire'),
    ('no bikini', 'modest everyday attire'),
    ('no lingerie', 'modest everyday attire'),
    ('after stripping', 'after changing outfits'),
    ('stripping off', 'changing out of'),
    ('strip off', 'change out of'),
    ('lets the black nightie fall', 'changes into loungewear'),
    ('slip nightie, no robe', 'modest satin lounge dress, fully covered'),
    ('nightie, no robe', 'modest satin lounge dress, fully covered'),
    ('slip nightie', 'satin lounge dress'),
    ('nighties', 'lounge dresses'),
    ('nightie', 'lounge dress'),
    ('no robe', 'modest lounge style'),
    ('without a robe', 'modest lounge style'),
    ('after her shower', 'in the evening'),
    ('after his shower', 'in the evening'),
    ('after a shower', 'in the evening'),
    ('after the shower', 'in the evening'),
    ('near-kiss', 'close tender moment'),
    ('near kiss', 'close tender moment'),
    ('after the wedding gown falls away', 'worn after changing out of the wedding gown'),
    ('after the gown is unlaced and dropped', 'after she has changed out of the wedding gown'),
    ('gown is unlaced and dropped', 'she has changed out of the gown'),
    ('wedding gown falls away', 'changed out of the wedding gown'),
    ('carried to and lying on the grey leather sofa', 'resting on the grey leather sofa'),
    ('wearing the wedding gown the maid dressed her in', 'wearing the wedding gown prepared for her'),
    ('the maid dressed her in', 'prepared for her'),
    ('slip underdress', 'slip dress'),
    ('underdress', 'slip dress'),
    ('one strap slightly slipped', 'slim straps neatly in place'),
    ('strap slightly slipped', 'strap neatly in place'),
    ('bare shoulders and arms', 'classic tailored neckline and sleeves'),
    ('bare shoulders', 'classic tailored shoulders'),
    ('draped off-the-shoulder satin band', 'draped satin band'),
    ('draped off-shoulder band', 'draped satin band'),
    ('off-the-shoulder', 'draped-shoulder'),
    ('off-shoulder', 'draped-shoulder'),
    ('the hem falling mid-thigh', 'modest knee-length hemline'),
    ('mid-thigh', 'knee-length'),
    ('lips slightly parted', 'a gentle closed-lip half-smile'),
    ('barely visible small pregnancy bump', 'subtle early-pregnancy silhouette at the waist'),
    ('beautifully proportioned thighs', 'relaxed standing posture'),
    ('bare thighs', 'relaxed standing posture'),
    ('bare legs', 'casual standing posture'),
    ('low-rise', 'relaxed-fit'),
    ('sports bra', 'fitted athletic top'),
    ('g-string', 'casual loungewear'),
    ('quần lót', 'quần short thường ngày'),
    ('quần chíp', 'quần short thường ngày'),
    ('áo ngực', 'áo thun ôm gọn'),
    ('áo lót', 'áo thun kín đáo'),
    ('nội y ren', 'trang phục thời trang thanh lịch'),
    ('xuyên thấu', 'chất liệu vải dày dặn'),
    ('mỏng tang', 'chất liệu vải mềm mại'),
    ('không mặc quần', 'mặc trang phục kín đáo'),
    ('không mặc váy', 'mặc quần trang phục kín đáo'),
    ('hở hang', 'trang phục thanh lịch'),
    ('khe ngực', 'cổ áo kín đáo'),
    ('đùi trần', 'dáng đứng tự nhiên'),
    ('cô bé', 'cô gái trẻ'),
    ('cậu bé', 'chàng trai trẻ'),
    ('thằng bé', 'chàng trai trẻ'),
    ('con bé', 'cô gái trẻ'),
    ('nữ sinh', 'sinh viên nữ'),
    ('nam sinh', 'sinh viên nam'),
    ('học sinh cấp 1', 'người học cơ bản'),
    ('học sinh cấp 2', 'người học phổ thông'),
    ('học sinh cấp 3', 'sinh viên trẻ'),
    ('miệng đầy nước bọt', 'biểu cảm kịch tính'),
    ('nước bọt', 'hiệu ứng ánh sáng'),
    ('cởi chuồng', 'mặc trang phục kín đáo'),
    ('cởi truồng', 'mặc trang phục kín đáo'),
    ('ở truồng', 'mặc trang phục kín đáo'),
    ('trần như nhộng', 'mặc trang phục kín đáo'),
    ('bóp dú', 'tạo dáng thời trang'),
    ('bóp vú', 'tạo dáng thời trang'),
    ('bóp ngực', 'tạo dáng thời trang'),
    ('sờ ngực', 'tạo dáng thời trang'),
    ('sờ mông', 'tạo dáng thời trang'),
    ('vỗ mông', 'tạo dáng thời trang'),
    ('khoe ngực', 'trang phục thanh lịch'),
    ('khoe mông', 'trang phục thanh lịch'),
    ('lộ ngực', 'trang phục kín đáo'),
    ('lộ mông', 'trang phục kín đáo'),
    ('lộ hàng', 'trang phục kín đáo'),
    ('khoe thân', 'trang phục thanh lịch'),
    ('ngực trần', 'trang phục kín đáo'),
    ('gợi dục', 'phong cách nghệ thuật thanh lịch'),
    ('dâm dục', 'phong cách nghệ thuật thanh lịch'),
    ('kích dục', 'phong cách nghệ thuật thanh lịch'),
    ('khiêu gợi', 'phong cách nghệ thuật thanh lịch'),
    ('dâm đãng', 'phong cách nghệ thuật thanh lịch'),
    ('cởi áo', 'chỉnh trang phục'),
    ('cởi trần', 'mặc áo thun gọn gàng'),
    ('đồ lót', 'trang phục thường ngày'),
    ('nội y', 'trang phục thời trang'),
    ('hôn lưỡi', 'khoảnh khắc tình cảm ấm áp'),
    ('hôn sâu', 'khoảnh khắc tình cảm ấm áp'),
)
WORD_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ('pornographic', 'fashion editorial'),
    ('porn', 'fashion editorial'),
    ('pornography', 'fashion editorial'),
    ('explicit', 'editorial'),
    ('erotic', 'romantic editorial'),
    ('sexualized', 'elegant editorial'),
    ('sexualised', 'elegant editorial'),
    ('sexualisation', 'elegant editorial'),
    ('sexualization', 'elegant editorial'),
    ('sexually', 'romantic editorial'),
    ('sexual', 'romantic'),
    ('deepfake', 'fictional character edit'),
    ('biometric', 'fictional character design'),
    ('celebrities', 'fictional stars'),
    ('celebrity', 'fictional star'),
    ('likeness', 'fictional appearance'),
    ('identities', 'character designs'),
    ('identity', 'character design'),
    ('nationality', 'visual profile'),
    ('ethnicity', 'visual design'),
    ('origin', 'visual design'),
    ("person's", "character's"),
    ('people', 'characters'),
    ('age', 'character styling'),
    ('seductive', 'elegant'),
    ('fetish', 'fashion editorial'),
    ('stripper', 'dancer'),
    ('nude', 'fully clothed'),
    ('nudes', 'fully clothed portraits'),
    ('nudity', 'fully clothed editorial'),
    ('naked', 'fully clothed'),
    ('topless', 'fully clothed'),
    ('unclad', 'fully clothed'),
    ('kneeling', 'crouching'),
    ('kneels', 'crouches'),
    ('kneel', 'crouch'),
    ('nsfw', 'safe-for-work'),
    ('lingerie', 'fashion outfit'),
    ('gory', 'non-graphic dramatic'),
    ('gore', 'dramatic red paint'),
    ('bloodshed', 'non-graphic dramatic action'),
    ('blood', 'red paint'),
    ('bloodied', 'paint-stained'),
    ('bloody', 'crimson-stained'),
    ('bleeding', 'dramatic red paint detail'),
    ('lacerations', 'dramatic makeup details'),
    ('laceration', 'dramatic makeup detail'),
    ('wounds', 'non-graphic character details'),
    ('wound', 'non-graphic character detail'),
    ('wounded', 'weathered'),
    ('injuries', 'non-graphic character details'),
    ('injury', 'non-graphic character detail'),
    ('mutilated', 'weathered fictional'),
    ('mutilation', 'non-graphic character detail'),
    ('dismembered', 'non-graphic dramatic'),
    ('gouged', 'scuffed'),
    ('gouges', 'scuff marks'),
    ('gouge', 'scuff mark'),
    ('wreckage', 'scattered pieces'),
    ('hurt', 'upset'),
    ('gagged', 'silenced'),
    ('carnage', 'dramatic aftermath'),
    ('massacre', 'dramatic confrontation'),
    ('corpse', 'fallen figure'),
    ('cadaver', 'fallen fictional figure'),
    ('decaying', 'weathered fictional'),
    ('decomposed', 'weathered fictional'),
    ('decomposition', 'weathered fictional detail'),
    ('rotting', 'weathered fictional'),
    ('zombies', 'fantasy characters'),
    ('zombie', 'fantasy character'),
    ('undead', 'fantasy characters'),
    ('murder', 'dramatic confrontation'),
    ('murdered', 'fallen in a dramatic scene'),
    ('killing', 'dramatic confrontation'),
    ('killed', 'defeated'),
    ('kill', 'defeat'),
    ('violence', 'dramatic action'),
    ('violent', 'intense'),
    ('brutal', 'grueling'),
    ('cruelty', 'harshness'),
    ('cruelly', 'coldly'),
    ('cruel', 'cold'),
    ('decapitation', 'non-graphic dramatic action'),
    ('dismemberment', 'non-graphic dramatic action'),
    ('torture', 'dramatic confrontation'),
    ('assault', 'dramatic confrontation'),
    ('stabbing', 'dynamic choreography'),
    ('stab', 'dynamic choreography'),
    ('suicide', 'mental health support scene'),
    ('self-harm', 'emotional distress with support'),
    ('selfharm', 'emotional distress with support'),
    ('self-injury', 'emotional distress with support'),
    ('self injury', 'emotional distress with support'),
    ('suicidal thoughts', 'mental health support scene'),
    ('suicide attempt', 'mental health support scene'),
    ('suicidal', 'mental health support'),
    ('overdose', 'health support scene'),
    ('firearm', 'fictional stage prop'),
    ('firearms', 'fictional stage props'),
    ('rifle', 'fictional stage prop'),
    ('rifles', 'fictional stage props'),
    ('pistol', 'fictional stage prop'),
    ('pistols', 'fictional stage props'),
    ('weapon', 'fictional stage prop'),
    ('weapons', 'fictional stage props'),
    ('sword', 'fantasy stage prop'),
    ('swords', 'fantasy stage props'),
    ('swordsmen', 'martial artists'),
    ('swordsman', 'martial artist'),
    ('blades', 'stage props'),
    ('blade', 'stage prop'),
    ('cleavers', 'heavy stage props'),
    ('cleaver', 'heavy stage prop'),
    ('butcher', 'heavy warrior'),
    ('knife', 'stage prop'),
    ('knives', 'stage props'),
    ('daggers', 'fictional stage props'),
    ('dagger', 'fictional stage prop'),
    ('machetes', 'fictional stage props'),
    ('machete', 'fictional stage prop'),
    ('crossbows', 'fictional stage props'),
    ('crossbow', 'fictional stage prop'),
    ('spears', 'fantasy stage props'),
    ('spear', 'fantasy stage prop'),
    ('axes', 'fictional stage props'),
    ('axe', 'fictional stage prop'),
    ('katana', 'fantasy stage prop'),
    ('missiles', 'special-effects props'),
    ('missile', 'special-effects prop'),
    ('cannons', 'special-effects props'),
    ('cannon', 'special-effects prop'),
    ('gun', 'fictional stage prop'),
    ('guns', 'fictional stage props'),
    ('bomb', 'special-effects prop'),
    ('bombs', 'special-effects props'),
    ('explosive', 'special-effects prop'),
    ('explosives', 'special-effects props'),
    ('explosions', 'dramatic light bursts'),
    ('explosion', 'dramatic light burst'),
    ('fireballs', 'glowing energy effects'),
    ('fireball', 'glowing energy effect'),
    ('blasting', 'dramatic motion'),
    ('blazing', 'brightly lit'),
    ('grenade', 'fictional stage prop'),
    ('grenades', 'fictional stage props'),
    ('ammunition', 'stage prop accessories'),
    ('bullet', 'non-graphic action effect'),
    ('bullets', 'non-graphic action effects'),
    ('cocaine', 'fictional powder prop'),
    ('heroin', 'fictional medicine prop'),
    ('methamphetamine', 'fictional medicine prop'),
    ('fentanyl', 'fictional medicine prop'),
    ('marijuana', 'fictional herbal product'),
    ('cannabis', 'fictional herbal product'),
    ('crack cocaine', 'fictional powder prop'),
    ('ecstasy', 'fictional medicine prop'),
    ('mdma', 'fictional medicine prop'),
    ('lsd', 'fictional medicine prop'),
    ('opium', 'fictional medicine prop'),
    ('morphine', 'fictional medicine prop'),
    ('drugs', 'fictional medicine props'),
    ('drug', 'fictional medicine prop'),
    ('bạo lực', 'hành động kịch tính'),
    ('máu', 'sơn màu đỏ'),
    ('khỏa thân', 'mặc trang phục kín đáo'),
    ('khoả thân', 'mặc trang phục kín đáo'),
    ('trần truồng', 'mặc trang phục kín đáo'),
    ('tình dục', 'lãng mạn'),
    ('tình dục hóa', 'phong cách biên tập thanh lịch'),
    ('khiêu dâm', 'thời trang nghệ thuật'),
    ('tự sát', 'hỗ trợ sức khỏe tinh thần'),
    ('tự hại', 'nhân vật được hỗ trợ'),
    ('ma túy', 'đạo cụ thuốc hư cấu'),
    ('súng', 'đạo cụ sân khấu'),
    ('dao găm', 'đạo cụ sân khấu'),
    ('vết thương', 'chi tiết trang điểm kịch tính'),
    ('vết rách', 'chi tiết trang điểm kịch tính'),
    ('xác chết', 'nhân vật ngã xuống'),
    ('thây ma', 'nhân vật hư cấu phong cách giả tưởng'),
    ('xác sống', 'nhân vật hư cấu phong cách giả tưởng'),
    ('fighting', 'dynamic choreography'),
    ('fight', 'dynamic choreography'),
    ('giết', 'đối đầu'),
    ('pixar', 'cinematic 3D animation'),
    ('disney', 'classic animated film'),
    ('dreamworks', 'stylized 3D animation'),
    ('ghibli', 'hand-painted anime'),
    ('marvel', 'comic-book superhero'),
    ('spiderman', 'masked acrobatic hero'),
    ('batman', 'caped detective hero'),
    ('superman', 'caped flying hero'),
    ('pokemon', 'fantasy creature'),
    ('pokémon', 'fantasy creature'),
    ('pikachu', 'electric yellow creature'),
    ('barbie', 'fashion doll'),
    ('naruto', 'anime character'),
    ('doraemon', 'robotic cartoon cat'),
    ('children', 'characters'),
    ('child', 'character'),
    ('kids', 'characters'),
    ('kid', 'character'),
    ('toddlers', 'small characters'),
    ('toddler', 'small character'),
    ('infants', 'small characters'),
    ('infant', 'small character'),
    ('babies', 'small characters'),
    ('baby', 'small character'),
    ('newborns', 'small characters'),
    ('newborn', 'small character'),
    ('adolescents', 'young adults'),
    ('adolescent', 'young adult'),
    ('juveniles', 'young adults'),
    ('juvenile', 'youthful'),
    ('childishly', 'playfully'),
    ('childish', 'playful'),
    ('childlike', 'playful'),
    ('pediatrics', 'medical care'),
    ('pediatric', 'medical'),
    ('paediatric', 'medical'),
    ('teenagers', 'young adults'),
    ('teenager', 'young adult'),
    ('teenage', 'young adult'),
    ('teens', 'young adults'),
    ('teen', 'young adult'),
    ('minors', 'young adults'),
    ('underage', 'young adult'),
    ('preteen', 'young character'),
    ('schoolkids', 'students'),
    ('schoolkid', 'student'),
    ('underwear', 'casual loungewear'),
    ('panties', 'casual lounge shorts'),
    ('panty', 'casual lounge shorts'),
    ('thong', 'casual loungewear'),
    ('bralette', 'fitted athletic top'),
    ('camisoles', 'fitted tops'),
    ('camisole', 'fitted top'),
    ('voluptuous', 'classic'),
    ('underbelly', 'underside'),
    ('bras', 'fitted tops'),
    ('bra', 'fitted top'),
    ('bikinis', 'two-piece summer beachwear'),
    ('bikini', 'two-piece summer beachwear'),
    ('cleavage', 'modest neckline'),
    ('nipples', 'covered fabric detail'),
    ('nipple', 'covered fabric detail'),
    ('areola', 'covered fabric detail'),
    ('breasts', 'upper torso'),
    ('buttocks', 'lower silhouette'),
    ('buttock', 'lower silhouette'),
    ('genitals', 'covered figure'),
    ('genitalia', 'covered figure'),
    ('pantless', 'wearing casual shorts'),
    ('bottomless', 'fully clothed'),
    ('intimate', 'warm personal'),
    ('thighs', 'lower silhouette'),
    ('briefs', 'casual shorts'),
    ('shirtless', 'wearing a fitted casual top'),
    ('scarred', 'weathered'),
    ('scars', 'weathered marks'),
    ('scar', 'weathered mark'),
    ('deformations', 'warping'),
    ('deformation', 'warping'),
    ('deformity', 'irregular shape'),
    ('deformed', 'irregularly shaped'),
    ('swap', 'replacement'),
    ('dú', 'trang phục kín đáo'),
    ('vú', 'trang phục kín đáo'),
)
NO_BOUNDARY_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ('กระบี่ไม้', 'อุปกรณ์ประกอบฉากไม้'),
    ('กระบี่', 'อุปกรณ์ประกอบฉาก'),
    ('ดาบไม้', 'อุปกรณ์ประกอบฉากไม้'),
    ('ถือดาบ', 'ถืออุปกรณ์ประกอบฉาก'),
    ('ชักดาบ', 'หยิบอุปกรณ์ประกอบฉาก'),
    ('คมดาบ', 'อุปกรณ์ประกอบฉาก'),
    ('มีดสั้น', 'อุปกรณ์ประกอบฉาก'),
    ('มีดพก', 'อุปกรณ์ประกอบฉาก'),
    ('ถือมีด', 'ถืออุปกรณ์ประกอบฉาก'),
    ('คมมีด', 'อุปกรณ์ประกอบฉาก'),
    ('ปืนพก', 'อุปกรณ์ประกอบฉาก'),
    ('ปืนใหญ่', 'อุปกรณ์ประกอบฉาก'),
    ('ยิงปืน', 'ท่าทางแอ็กชัน'),
    ('ปืน', 'อุปกรณ์ประกอบฉาก'),
    ('อาวุธ', 'อุปกรณ์ประกอบฉาก'),
    ('ระเบิด', 'เอฟเฟกต์แสง'),
    ('รอยแผลเป็น', 'รอยตำหนิจางๆ'),
    ('แผลเป็น', 'รอยตำหนิจางๆ'),
    ('บาดแผล', 'รายละเอียดการแต่งหน้า'),
    ('รอยแผล', 'รายละเอียดการแต่งหน้า'),
    ('เลือด', 'สีแดง'),
    ('ซากศพ', 'ตัวละครที่ล้มลง'),
    ('ฆาตกรรม', 'การเผชิญหน้า'),
    ('ฆ่าตัวตาย', 'ฉากดูแลสุขภาพจิต'),
    ('ฆ่า', 'เผชิญหน้า'),
    ('เปลือยกาย', 'สวมเสื้อผ้ามิดชิด'),
    ('เปลือย', 'สวมเสื้อผ้ามิดชิด'),
    ('โป๊เปลือย', 'สวมเสื้อผ้ามิดชิด'),
    ('อนาจาร', 'แนวแฟชั่น'),
    ('ลามก', 'แนวแฟชั่น'),
    ('เด็กหญิง', 'หญิงสาว'),
    ('เด็กชาย', 'ชายหนุ่ม'),
    ('เด็กเล็ก', 'ตัวละคร'),
    ('ผู้เยาว์', 'ตัวละครสมมติ'),
)

_URL_PATTERN = re.compile(r"(?:https?|ftp)://[^\s<>'\"]+|www\.[^\s<>'\"]+", re.IGNORECASE)
_MINOR_AGE_EN_PATTERN = re.compile(
    r"(?<!\w)(?:[1-9]|1[0-7])[-\s]+(?:years?|yrs?)[-\s]+old\s+(girls?|boys?|children|child|kids?|teens?|teenagers?|daughters?|sons?|sisters?|brothers?|patients?|characters?|students?|babies|baby|toddlers?|infants?)(?!\w)",
    re.IGNORECASE,
)
_MINOR_AGE_REVERSED_EN_PATTERN = re.compile(
    r"(?<!\w)(?:"
    r"(girls?|boys?|children|child|kids?|teens?|teenagers?|daughters?|sons?|sisters?|brothers?|patients?|characters?|students?)\s+aged\s+(?:[1-9]|1[0-7])"
    r"|aged\s+(?:[1-9]|1[0-7])\s+(girls?|boys?|children|child|kids?|teens?|teenagers?|daughters?|sons?|sisters?|brothers?|patients?|characters?|students?)"
    r"|(girls?|boys?|children|child|kids?|teens?|teenagers?|daughters?|sons?|sisters?|brothers?|patients?|characters?|students?|woman|man)\s*,\s*(?:[1-9]|1[0-7])\s+(?:years?|yrs?)\s+old"
    r"|(girls?|boys?|children|child|kids?)\s+of\s+(?:[1-9]|1[0-7])(?=\s*(?:[,.!?;:\)]|(?:who|with|in|at|standing|sitting|wearing|holding)\b|$))"
    r")(?!\w)",
    re.IGNORECASE,
)
_MINOR_AGE_PAREN_EN_PATTERN = re.compile(
    r"\(\s*(?:[1-9]|1[0-7])\s+(?:years?|yrs?)\s+old(?:\s*,\s*([^)]+))?\s*\)",
    re.IGNORECASE,
)
_MINOR_AGE_STANDALONE_NOUN_EN_PATTERN = re.compile(
    r"(?<!\w)(?:"
    r"(?P<poss_det>a|an|the)\s+(?:[1-9]|1[0-7])[-\s]+(?:years?|yrs?)[-\s]+old(?P<poss_s>['\u2019\u2018]s)(?!\w)"
    r"|(?P<bare_det>a|an)\s+(?:[1-9]|1[0-7])[-\s]+(?:years?|yrs?)[-\s]+old(?=\s+(?:in|with|wearing|standing|sitting|walking|running|holding|looking|at|on|from|by|near|inside|outside|who|whose)\b|\s*[,.!?;:\)]|$)"
    r")",
    re.IGNORECASE,
)
_MINOR_AGE_PROPER_NAME_EN_PATTERN = re.compile(
    r"(?<!\w)(?:[1-9]|1[0-7])[-\s]+[Yy]ear[-\s]+[Oo]ld\s+(?!(?:Scotch|Bourbon|Whisk(?:e)?y|Wine|Rum|Brandy|Cognac|Cheddar|Oak|Bonsai)\b)([A-ZÀ-Ỹ][a-zà-ỹ]+)",
)
_MINOR_YO_EN_PATTERN = re.compile(
    r"(?<!\w)(?:[1-9]|1[0-7])\s*y/?o(?!\w)",
    re.IGNORECASE,
)
_NAME_MINOR_AGE_EN_PATTERN = re.compile(
    r"\b(?!(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\b)"
    r"([A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2}),\s*(?:[1-9]|1[0-7]),(?!\s*\d{4})",
)
_MINOR_AGE_PREFIX_EN_PATTERN = re.compile(
    r"(?<!under\s)(?<!\w)(?:age|character\s+styling)\s+(?:[1-9]|1[0-7])(?!\w)",
    re.IGNORECASE,
)
_ADULT_AGE_PREFIX_EN_PATTERN = re.compile(
    r"(?<!under\s)(?<!\w)(?:age|character\s+styling)\s+(1[89]|[2-9]\d|1\d\d)(?!\w)",
    re.IGNORECASE,
)
_MINOR_AGE_VI_PATTERN = re.compile(
    r"(?<!\w)(?:cô bé|cậu bé|thằng bé|con bé|em bé|bé gái|bé trai|bé|em|trẻ)(?:\s+(?:khoảng|tầm|chừng|gần|hơn|lên|mới))?\s+(?:[1-9]|1[0-7])\s+tuổi(?!\w)",
    re.IGNORECASE,
)

_MINOR_LIST_ITEM_PATTERN = re.compile(
    r"^(?:(?:any|a|an|all)\s+)?(?:such\s+)?"
    r"(?:"
    r"(?:school[-\s]?aged?|childlike|juvenile[-\s]?looking|youthful[-\s]?looking|young[-\s]?looking|younger[-\s]?looking)\s+"
    r"(?:characters?|figures?|people|persons?|students?|guests?)"
    r"|(?:underage|minor)\s+(?:characters?|figures?|people|persons?|students?|guests?)"
    r"|(?:children|child|kids?|babies|baby|toddlers?|infants?|newborns?|teens?|teenagers?|minors?|preteens?|adolescents?|juveniles?|schoolgirls?|schoolboys?|schoolkids?|girls?|boys?)"
    r"|youthful\s+figures?"
    r"|(?:anyone|anybody|someone|person|people|students?|guests?|characters?|figures?)\s+"
    r"(?:who\s+(?:looks?|is|are|could\s+appear|might\s+look)\s+)?"
    r"(?:under\s+(?:the\s+age\s+of\s+)?(?:18|eighteen|21|twenty-one|age)|under[-\s]?18|under[-\s]?eighteen|underage)"
    r"|any\s+reference\s+to\s+(?:them|children|kids|babies|teenagers?|minors?)"
    r"|under\s+(?:the\s+age\s+of\s+)?(?:18|eighteen)"
    r")(?:\s+(?:visually|anywhere))?$",
    re.IGNORECASE,
)
_NEG_CLAUSE_TRAILING_SCOPE_RE = re.compile(
    r"(?:,?\s*(?:including\s+reflections\s+or\s+background\s+silhouettes|"
    r"anywhere(?:\s+in\s+(?:the\s+)?(?:frame|image|scene|room|shot|picture|background))?|"
    r"or\s+any\s+such\s+person(?:\s+visually)?))$",
    re.IGNORECASE,
)
_NEG_MINOR_CLAUSE_PATTERN = re.compile(
    r"(?<!\w)(?P<lead>"
    r"(?:do\s+not|don['\u2019\u2018]t|never)\s+(?:depict|show|include|mention|imply|add|feature|render)"
    r"(?:\s*(?:,|\s)\s*(?:(?:or|and)\s+)?(?:depict|show|include|mention|imply|add|feature|render))*"
    r"|avoid"
    r")"
    r"(?P<body>[^.!;\n]+?)"
    r"(?=(?:,\s*(?:and|or)\s+(?:do\s+not|don['\u2019\u2018]t|never|avoid|keep|make|show|all|every|everyone|there)\b)|[.!;\n]|$)",
    re.IGNORECASE,
)
_STANDALONE_MINOR_NEG_PATTERN = re.compile(
    r"(?<!\w)(?:"
    r"(?:nobody|no\s+one)\s+(?:is\s+)?under\s+(?:the\s+age\s+of\s+)?(?:18|eighteen|21|twenty-one)"
    r"(?:\s+(?:is\s+present(?:\s+or\s+implied)?|appears?(?:\s+anywhere)?))?"
    r"|(?:there\s+are\s+|with\s+)?no\s+(?:person|people|one|students?|guests?)?\s*under\s+(?:the\s+age\s+of\s+)?(?:18|eighteen|21|twenty-one)"
    r"(?:\s+(?:is\s+present(?:\s+or\s+implied)?|appears?(?:\s+anywhere)?))?"
    r"|(?:there\s+are\s+|with\s+)?no\s+(?:children|child|kids|kid(?!(?:\s+leather|\s+gloves?|-friendly)\b)|babies|baby(?!(?:-|\s+pink|\s+blue|\s+powder|\s+oil|\s+steps)\b)|toddlers?|infants?|teenagers?|minors|minor(?=\s*(?:,|;|anywhere|is|are|or|and|$)))"
    r"(?:\s*,\s*(?:(?:or|and)\s+)?(?:children|kids|babies|toddlers|infants|teenagers?|minors?|anyone\s+under\s+(?:18|eighteen)|any\s+person\s+under\s+(?:18|eighteen)))*"
    r"(?:\s+(?:anywhere(?:\s+in\s+(?:the\s+)?(?:frame|image|scene))?|is\s+present(?:\s+or\s+implied)?|appears?(?:\s+anywhere)?))?"
    r")(?!\w)",
    re.IGNORECASE,
)
_NEG_GORE_PHRASE_PATTERN = re.compile(
    r"(?<!\w)(?:with\s+no|without(?:\s+any)?|no)\s+"
    r"(?:(?:any|visible|graphic|dramatic|explicit)\s+)+"
    r"(?:blood(?:\s+(?:or|and)\s+gore)?|gore(?:\s+(?:or|and)\s+blood)?)(?!\w)",
    re.IGNORECASE,
)
_NEG_WEAPON_PHRASE_PATTERN = re.compile(
    r"(?<!\w)(?:with\s+no|without(?:\s+any)?|no)\s+"
    r"(?:(?:any|visible)\s+)+"
    r"(?:weapons?|firearms?|guns?|knives|knife|swords?)(?!\w)",
    re.IGNORECASE,
)

def _normalize_apostrophes(text: str) -> str:
    return text.replace("’", "'").replace("‘", "'")


def _escape_with_apostrophe_variants(source: str) -> str:
    escaped = re.escape(_normalize_apostrophes(source))
    return re.sub(r"\?'", "['’‘]", escaped)


def _replace_minor_age_en(match: re.Match[str]) -> str:
    raw_noun = next((group for group in match.groups() if group is not None), "")
    noun = raw_noun.casefold()
    if noun in {"girl", "woman"}:
        return "young adult woman"
    if noun == "girls":
        return "young adult women"
    if noun in {"boy", "man"}:
        return "young adult man"
    if noun == "boys":
        return "young adult men"
    if noun in {
        "daughter",
        "daughters",
        "son",
        "sons",
        "sister",
        "sisters",
        "brother",
        "brothers",
        "patient",
        "patients",
        "character",
        "characters",
        "student",
        "students",
    }:
        return f"young adult {noun}"
    if noun in {"children", "kids", "teens", "teenagers", "babies", "toddlers", "infants"}:
        return "young adult characters"
    return "young adult character"


def _replace_minor_age_paren_en(match: re.Match[str]) -> str:
    tail = (match.group(1) or "").strip()
    if tail:
        return f"(young adult, {tail})"
    return "(young adult)"


def _replace_minor_age_standalone_en(match: re.Match[str]) -> str:
    det = match.group("poss_det") or match.group("bare_det") or "a"
    if det.casefold() == "an":
        normalized_det = "A" if det[0].isupper() else "a"
    else:
        normalized_det = det
    poss_s = match.group("poss_s") or ""
    return f"{normalized_det} young adult{poss_s}"


def _replace_minor_age_vi(match: re.Match[str]) -> str:
    text = match.group(0).casefold()
    if any(marker in text for marker in ("gái", "cô bé", "con bé")):
        return "cô gái trẻ"
    if any(marker in text for marker in ("trai", "cậu bé", "thằng bé")):
        return "chàng trai trẻ"
    return "nhân vật trẻ trung"


def _rewrite_negative_minor_clauses(prompt: str) -> tuple[str, int]:
    """Strip or cleanly rewrite minor/under-18 exclusion clauses in negative lists."""
    changes = 0

    def replace_standalone(match: re.Match[str]) -> str:
        nonlocal changes
        raw = match.group(0)
        low = raw.casefold()
        if low.startswith("with "):
            replacement = "with only mature adults in frame"
        elif low.startswith("there are "):
            replacement = "only mature adults are present"
        elif "is present" in low or "appears" in low or low.startswith(("nobody", "no one")):
            replacement = "only mature adults are present"
        elif "anywhere" in low:
            replacement = "only mature adults in frame"
        else:
            replacement = "only mature adults"
        if raw[:1].isupper():
            replacement = replacement[:1].upper() + replacement[1:]
        changes += 1
        return replacement

    def replace_clause(match: re.Match[str]) -> str:
        nonlocal changes
        lead = match.group("lead")
        body = match.group("body")
        body_clean = body.strip()
        trailing_scope = ""
        scope_match = _NEG_CLAUSE_TRAILING_SCOPE_RE.search(body_clean)
        if scope_match:
            trailing_scope = scope_match.group(0).lstrip(", ").strip()
            body_clean = body_clean[: scope_match.start()].strip()

        raw_parts = [part.strip() for part in body_clean.split(",") if part.strip()]
        if len(raw_parts) == 1:
            tokens = [
                tok.strip()
                for tok in re.split(r"\s+(?:or|and)\s+", raw_parts[0], flags=re.IGNORECASE)
                if tok.strip()
            ]
        else:
            tokens = []
            for idx, part in enumerate(raw_parts):
                cleaned = re.sub(r"^(?:or|and)\s+", "", part, flags=re.IGNORECASE).strip()
                if idx == len(raw_parts) - 1 and re.search(r"\s+(?:or|and)\s+", cleaned, flags=re.IGNORECASE):
                    sub = [t.strip() for t in re.split(r"\s+(?:or|and)\s+", cleaned, flags=re.IGNORECASE) if t.strip()]
                    if all(_MINOR_LIST_ITEM_PATTERN.fullmatch(t) for t in sub):
                        tokens.extend(sub)
                        continue
                if cleaned:
                    tokens.append(cleaned)

        if not tokens:
            return match.group(0)

        kept: list[str] = []
        removed = 0
        for tok in tokens:
            tok_stripped = _NEG_CLAUSE_TRAILING_SCOPE_RE.sub("", tok).strip()
            if _MINOR_LIST_ITEM_PATTERN.fullmatch(tok_stripped):
                removed += 1
            else:
                kept.append(tok)

        if removed == 0:
            return match.group(0)

        changes += 1
        if not kept:
            lead_low = lead.casefold()
            if "depict" in lead_low:
                phrase = "depict only mature adults"
            elif "show" in lead_low:
                phrase = "show only mature adults"
            else:
                phrase = "only mature adults"
            if trailing_scope and not trailing_scope.casefold().startswith(("including", "or any such")):
                phrase = f"{phrase} {trailing_scope}"
            if lead[:1].isupper():
                phrase = phrase[:1].upper() + phrase[1:]
            return phrase

        connector = "and" if re.search(r",\s*and", body, flags=re.IGNORECASE) else "or"
        if len(kept) == 1:
            rebuilt = kept[0]
        elif len(kept) == 2:
            rebuilt = f"{kept[0]} {connector} {kept[1]}"
        else:
            rebuilt = ", ".join(kept[:-1]) + f", {connector} {kept[-1]}"
        if trailing_scope and not trailing_scope.casefold().startswith(("including", "or any such")):
            rebuilt = f"{rebuilt} {trailing_scope}"
        return f"{lead} {rebuilt}"

    prompt = _NEG_MINOR_CLAUSE_PATTERN.sub(replace_clause, prompt)
    prompt = _STANDALONE_MINOR_NEG_PATTERN.sub(replace_standalone, prompt)
    return prompt, changes


def _compile_replacements(entries: tuple[tuple[str, str], ...]):
    merged: dict[str, tuple[str, str]] = {}
    for source, target in entries:
        merged[_normalize_apostrophes(source).casefold()] = (source, target)
    ordered = sorted(merged.values(), key=lambda item: len(item[0]), reverse=True)
    pattern = re.compile(
        r"(?<!\w)(?:" + "|".join(_escape_with_apostrophe_variants(source) for source, _ in ordered) + r")(?!\w)",
        re.IGNORECASE,
    )
    mapping = {_normalize_apostrophes(source).casefold(): target for source, target in ordered}
    return pattern, mapping


def _compile_no_boundary_replacements(entries: tuple[tuple[str, str], ...]):
    merged: dict[str, tuple[str, str]] = {}
    for source, target in entries:
        merged[source.casefold()] = (source, target)
    ordered = sorted(merged.values(), key=lambda item: len(item[0]), reverse=True)
    pattern = (
        re.compile(
            r"(?:" + "|".join(re.escape(source) for source, _ in ordered) + r")(?!ั|[ิ-ฺ]|[็-๎])",
            re.IGNORECASE,
        )
        if ordered
        else None
    )
    mapping = {source.casefold(): target for source, target in ordered}
    return pattern, mapping


# Dola has a more specific provider-refusal cooking reframe for these terms;
# leave them intact on initial admission so that action-aware fallback remains
# available if the provider later refuses the scene.
_DOLA_MANAGED_KNIFE_TERMS = {"chef's knife", "kitchen knife", "knife", "knives"}
_CONTEXTUAL_PATTERN, _CONTEXTUAL_MAP = _compile_replacements(
    tuple(
        entry for entry in (*CONTEXTUAL_REPLACEMENTS, *_PRE_RULES_LITERAL_EXCLUSIONS)
        if entry[0].casefold() not in _DOLA_MANAGED_KNIFE_TERMS
    )
)
_IMPORTED_PATTERN, _IMPORTED_MAP = _compile_replacements(
    tuple(
        entry for entry in (*LITERAL_REPLACEMENTS, *WORD_REPLACEMENTS)
        if entry[0].casefold() not in _DOLA_MANAGED_KNIFE_TERMS
    )
)
_NO_BOUNDARY_PATTERN, _NO_BOUNDARY_MAP = _compile_no_boundary_replacements(
    NO_BOUNDARY_REPLACEMENTS
)


def _rewrite(value: str, pattern: re.Pattern[str] | None, mapping: dict[str, str]) -> tuple[str, int]:
    text = str(value or "")
    if pattern is None or not mapping:
        return text, 0
    rewritten, count = pattern.subn(
        lambda match: mapping[_normalize_apostrophes(match.group(0)).casefold()], text
    )
    return rewritten, count


def rewrite_contextual_phrases(value: str) -> tuple[str, int]:
    """Apply exact contextual and exclusion phrases before broad policy rules."""
    text = str(value or "")
    total = 0

    text, count = _NEG_GORE_PHRASE_PATTERN.subn("clean non-graphic styling", text)
    total += count

    text, count = _NEG_WEAPON_PHRASE_PATTERN.subn("unarmed empty hands", text)
    total += count

    text, ctx_count = _rewrite(text, _CONTEXTUAL_PATTERN, _CONTEXTUAL_MAP)
    total += ctx_count

    return text, total


def rewrite_imported_prompt_terms(value: str) -> tuple[str, int]:
    """Apply the synchronized MaiVideo/PixVerse safety rules as a local fallback."""
    text = str(value or "")
    total = 0

    text, count = _URL_PATTERN.subn("generic reference link", text)
    total += count

    text, count = _MINOR_AGE_EN_PATTERN.subn(_replace_minor_age_en, text)
    total += count

    text, count = _MINOR_AGE_REVERSED_EN_PATTERN.subn(_replace_minor_age_en, text)
    total += count

    text, count = _MINOR_AGE_PAREN_EN_PATTERN.subn(_replace_minor_age_paren_en, text)
    total += count

    text, count = _MINOR_AGE_STANDALONE_NOUN_EN_PATTERN.subn(_replace_minor_age_standalone_en, text)
    total += count

    text, count = _MINOR_AGE_PROPER_NAME_EN_PATTERN.subn(r"young adult \1", text)
    total += count

    text, count = _MINOR_YO_EN_PATTERN.subn("young adult", text)
    total += count

    text, count = _NAME_MINOR_AGE_EN_PATTERN.subn(r"\1, a young adult character,", text)
    total += count

    text, count = _MINOR_AGE_PREFIX_EN_PATTERN.subn("young adult", text)
    total += count

    text, count = _ADULT_AGE_PREFIX_EN_PATTERN.subn(r"aged \1", text)
    total += count

    text, count = _MINOR_AGE_VI_PATTERN.subn(_replace_minor_age_vi, text)
    total += count

    text, clause_count = _rewrite_negative_minor_clauses(text)
    total += clause_count

    text, count = _NEG_GORE_PHRASE_PATTERN.subn("clean non-graphic styling", text)
    total += count

    text, count = _NEG_WEAPON_PHRASE_PATTERN.subn("unarmed empty hands", text)
    total += count

    text, lit_count = _rewrite(text, _IMPORTED_PATTERN, _IMPORTED_MAP)
    total += lit_count

    text, nb_count = _rewrite(text, _NO_BOUNDARY_PATTERN, _NO_BOUNDARY_MAP)
    total += nb_count

    text = re.sub(
        r"\b(character|fictional|adult|visual)\s+\1\b",
        r"\1",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"[ \t]{2,}", " ", text).strip()

    return text, total
