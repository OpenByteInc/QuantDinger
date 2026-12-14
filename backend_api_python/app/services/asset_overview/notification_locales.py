"""Portfolio notifications share the user's saved report locale."""
LABELS = {
    "en-US": ("Live", "Simulation", "Risk alert", "AI daily report"),
    "zh-CN": ("实盘", "模拟", "风险提醒", "AI 日报"),
    "zh-TW": ("實盤", "模擬", "風險提醒", "AI 日報"),
    "ko-KR": ("실전", "모의", "위험 알림", "AI 일일 보고서"),
    "ja-JP": ("実取引", "シミュレーション", "リスク通知", "AI 日次レポート"),
    "de-DE": ("Live", "Simulation", "Risikowarnung", "KI-Tagesbericht"),
    "fr-FR": ("Réel", "Simulation", "Alerte de risque", "Rapport IA quotidien"),
    "ru-RU": ("Реальный", "Демо", "Риск", "Отчёт ИИ за день"),
    "ar-SA": ("حقيقي", "محاكاة", "تنبيه المخاطر", "تقرير الذكاء الاصطناعي اليومي"),
    "th-TH": ("จริง", "จำลอง", "แจ้งเตือนความเสี่ยง", "รายงาน AI รายวัน"),
    "vi-VN": ("Thực", "Mô phỏng", "Cảnh báo rủi ro", "Báo cáo AI hằng ngày"),
}

# Reading the selected book, then the recovery message if no usable snapshot exists.
REVIEW = {
    "en-US": ("Reading your portfolio snapshot…", "No usable snapshot for this portfolio. Refresh Assets and try again."),
    "zh-CN": ("正在读取组合快照…", "该组合暂无可用快照。请刷新资产总览后重试。"),
    "zh-TW": ("正在讀取組合快照…", "此組合暫無可用快照。請重新整理資產總覽後再試。"),
    "ko-KR": ("포트폴리오를 확인하는 중…", "사용 가능한 스냅샷이 없습니다. 자산 개요를 새로 고친 후 다시 시도하세요."),
    "ja-JP": ("ポートフォリオを確認中…", "利用できるスナップショットがありません。資産概要を更新してから再度お試しください。"),
    "de-DE": ("Portfolio wird abgerufen…", "Keine verfügbaren Portfoliodaten. Aktualisiere die Vermögensübersicht und versuche es erneut."),
    "fr-FR": ("Lecture du portefeuille…", "Aucun instantané disponible. Actualisez la vue des actifs et réessayez."),
    "ru-RU": ("Загрузка данных портфеля…", "Снимок портфеля недоступен. Обновите обзор активов и повторите попытку."),
    "ar-SA": ("جارٍ قراءة لقطة المحفظة…", "لا توجد لقطة متاحة لهذه المحفظة. حدّث نظرة عامة على الأصول وحاول مجددًا."),
    "th-TH": ("กำลังอ่านข้อมูลพอร์ต…", "ไม่มีข้อมูลพอร์ตที่ใช้ได้ โปรดรีเฟรชหน้าภาพรวมสินทรัพย์แล้วลองอีกครั้ง"),
    "vi-VN": ("Đang đọc dữ liệu danh mục…", "Chưa có dữ liệu danh mục khả dụng. Hãy làm mới tổng quan tài sản và thử lại."),
}
