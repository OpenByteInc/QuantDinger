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


NEWS_COUNT = {
    "zh-CN": "{instrument} {count} 条",
    "zh-TW": "{instrument} {count} 則",
    "ja-JP": "{instrument} {count}件",
    "ko-KR": "{instrument} {count}건",
}


NEWS_COVERAGE = {
    "zh-CN": ("持仓新闻", "有新线索", "未发现新线索", "部分来源不可用", "查询失败", "查询超时", "暂不支持"),
    "zh-TW": ("持倉新聞", "有新消息", "未發現新消息", "部分來源無法使用", "查詢失敗", "查詢逾時", "暫不支援"),
    "en-US": ("Portfolio news", "New items", "No new items found", "Partial coverage", "Lookup failed", "Timed out", "Unsupported"),
    "ja-JP": ("保有銘柄のニュース", "新着あり", "新着なし", "一部の情報源を取得できず", "取得失敗", "タイムアウト", "対象外"),
    "ko-KR": ("보유 종목 뉴스", "새 소식", "새 소식 없음", "일부 출처 미확인", "조회 실패", "시간 초과", "미지원"),
    "fr-FR": ("Actualités du portefeuille", "Nouveautés", "Aucune nouveauté trouvée", "Sources incomplètes", "Échec de recherche", "Délai dépassé", "Non pris en charge"),
    "de-DE": ("Depotnachrichten", "Neue Meldungen", "Keine neuen Meldungen gefunden", "Quellen unvollständig", "Abruf fehlgeschlagen", "Zeitüberschreitung", "Nicht unterstützt"),
    "ru-RU": ("Новости портфеля", "Есть новости", "Новых сообщений не найдено", "Не все источники доступны", "Ошибка поиска", "Время ожидания истекло", "Не поддерживается"),
    "ar-SA": ("أخبار المحفظة", "أخبار جديدة", "لم نجد أخبارًا جديدة", "بعض المصادر غير متاحة", "فشل البحث", "انتهت المهلة", "غير مدعوم"),
    "th-TH": ("ข่าวพอร์ต", "มีข่าวใหม่", "ไม่พบข่าวใหม่", "แหล่งข้อมูลไม่ครบ", "ค้นหาไม่สำเร็จ", "หมดเวลา", "ไม่รองรับ"),
    "vi-VN": ("Tin danh mục", "Có tin mới", "Chưa thấy tin mới", "Thiếu một số nguồn", "Tra cứu thất bại", "Hết thời gian", "Chưa hỗ trợ"),
}
