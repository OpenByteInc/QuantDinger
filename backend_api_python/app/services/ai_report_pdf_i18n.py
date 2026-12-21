"""Publication labels for the professional PDF, keyed by the report locale."""

_KEYS = (
    "as_of", "quote", "trade", "chart", "bars", "support", "resistance", "cases", "case", "target",
    "weight", "candidate", "sources", "limitations", "metric", "observed", "provider", "date",
    "USStock", "HKStock", "CNStock", "Crypto", "Futures", "Forex",
)
_CLOSE = {
    "en": "Close", "zh-CN": "收盘价", "zh-TW": "收盤價", "ja": "終値", "ko": "종가",
    "de": "Schlusskurs", "fr": "Clôture", "ru": "Закрытие", "ar": "الإغلاق", "th": "ราคาปิด", "vi": "Đóng cửa",
}
_REFERENCE = {
    "en": "Document or series", "zh-CN": "文件或数据", "zh-TW": "文件或資料", "ja": "資料名",
    "ko": "문서 또는 데이터", "de": "Dokument oder Reihe", "fr": "Document ou série", "ru": "Документ или ряд",
    "ar": "المستند أو السلسلة", "th": "เอกสารหรือชุดข้อมูล", "vi": "Tài liệu hoặc chuỗi số liệu",
}
_PARTIAL = {
    "en": "The model response was incomplete. This note includes only complete paragraphs.",
    "zh-CN": "模型回复未完成，本报告仅保留已完整生成的段落。",
    "zh-TW": "模型回覆未完成，本報告僅保留已完整產生的段落。",
    "ja": "モデルの応答が途中で終了したため、完全な段落のみを掲載しています。",
    "ko": "모델 응답이 중단되어 완성된 문단만 표시합니다.",
    "de": "Die Modellantwort war unvollständig. Der Bericht enthält nur vollständige Absätze.",
    "fr": "La réponse du modèle est incomplète. Seuls les paragraphes complets sont repris.",
    "ru": "Модель вернула неполный ответ. В отчёт включены только завершённые абзацы.",
    "ar": "لم تكتمل إجابة النموذج. يتضمن هذا التقرير الفقرات المكتملة فقط.",
    "th": "คำตอบของโมเดลไม่สมบูรณ์ รายงานนี้แสดงเฉพาะย่อหน้าที่สมบูรณ์เท่านั้น",
    "vi": "Phản hồi của mô hình chưa hoàn tất. Báo cáo chỉ chứa các đoạn văn hoàn chỉnh.",
}
_LABELS = {
    "en": (
        "Data as of", "Price", "Trade action", "Price action", "bars", "Support", "Resistance",
        "Scenarios and triggers", "Case", "Reference target", "Weight", "Watch only · No entry recommendation",
        "Sources", "Data limitations", "Metric", "Observed value", "Provider", "Date",
        "US equities", "Hong Kong equities", "China A-shares", "Digital assets", "Futures", "Foreign exchange",
    ),
    "zh-CN": (
        "数据截至", "参考价格", "交易动作", "价格走势", "根 K 线", "支撑", "阻力",
        "情景与触发条件", "情景", "参考目标", "权重", "备选方案 · 仅供观察，暂不入场",
        "资料来源", "数据局限", "指标", "观测值", "来源", "日期",
        "美股", "港股", "A 股", "数字资产", "期货", "外汇",
    ),
    "zh-TW": (
        "資料截至", "參考價格", "交易行動", "價格走勢", "根 K 線", "支撐", "阻力",
        "情境與觸發條件", "情境", "參考目標", "權重", "備選方案 · 僅供觀察，暫不進場",
        "資料來源", "資料限制", "指標", "觀測值", "來源", "日期",
        "美股", "港股", "A 股", "數位資產", "期貨", "外匯",
    ),
    "ja": (
        "データ基準時点", "参考価格", "取引判断", "値動き", "本", "支持線", "抵抗線",
        "シナリオと条件", "シナリオ", "参考目標", "比率", "監視用 · エントリーの推奨ではありません",
        "情報源", "データの制約", "指標", "観測値", "提供元", "日付",
        "米国株", "香港株", "中国A株", "暗号資産", "先物", "外国為替",
    ),
    "ko": (
        "데이터 기준 시각", "참고 가격", "거래 판단", "가격 추이", "개 봉", "지지선", "저항선",
        "시나리오와 조건", "시나리오", "참고 목표", "비중", "관찰용 · 진입 권고가 아님",
        "출처", "데이터 제한", "지표", "관측값", "제공처", "날짜",
        "미국 주식", "홍콩 주식", "중국 A주", "디지털 자산", "선물", "외환",
    ),
    "de": (
        "Datenstand", "Kurs", "Handelsaktion", "Kursverlauf", "Kerzen", "Unterstützung", "Widerstand",
        "Szenarien und Auslöser", "Szenario", "Kursziel", "Gewicht", "Nur zur Beobachtung · Keine Einstiegsempfehlung",
        "Quellen", "Datengrenzen", "Kennzahl", "Messwert", "Anbieter", "Datum",
        "US-Aktien", "Hongkonger Aktien", "Chinesische A-Aktien", "Digitale Anlagen", "Futures", "Devisen",
    ),
    "fr": (
        "Données au", "Cours", "Décision", "Évolution du cours", "bougies", "Support", "Résistance",
        "Scénarios et déclencheurs", "Scénario", "Objectif indicatif", "Poids", "À surveiller · Aucune recommandation d’entrée",
        "Sources", "Limites des données", "Indicateur", "Valeur", "Fournisseur", "Date",
        "Actions américaines", "Actions de Hong Kong", "Actions A chinoises", "Actifs numériques", "Contrats à terme", "Devises",
    ),
    "ru": (
        "Данные на", "Цена", "Действие", "Динамика цены", "свечей", "Поддержка", "Сопротивление",
        "Сценарии и условия", "Сценарий", "Ориентир", "Вес", "Для наблюдения · Вход не рекомендуется",
        "Источники", "Ограничения данных", "Показатель", "Значение", "Источник", "Дата",
        "Акции США", "Акции Гонконга", "Акции типа A", "Цифровые активы", "Фьючерсы", "Валюты",
    ),
    "ar": (
        "البيانات حتى", "السعر", "قرار التداول", "حركة السعر", "شموع", "دعم", "مقاومة",
        "السيناريوهات والشروط", "السيناريو", "الهدف المرجعي", "الوزن", "للمراقبة فقط · لا توصية بالدخول",
        "المصادر", "قيود البيانات", "المؤشر", "القيمة", "المزود", "التاريخ",
        "الأسهم الأمريكية", "أسهم هونغ كونغ", "الأسهم الصينية", "الأصول الرقمية", "العقود الآجلة", "العملات الأجنبية",
    ),
    "th": (
        "ข้อมูล ณ", "ราคา", "การตัดสินใจ", "การเคลื่อนไหวของราคา", "แท่ง", "แนวรับ", "แนวต้าน",
        "สถานการณ์และเงื่อนไข", "กรณี", "เป้าหมายอ้างอิง", "น้ำหนัก", "สำหรับติดตามเท่านั้น ไม่ใช่คำแนะนำให้เข้าซื้อขาย",
        "แหล่งข้อมูล", "ข้อจำกัดของข้อมูล", "ตัวชี้วัด", "ค่าที่สังเกต", "ผู้ให้บริการ", "วันที่",
        "หุ้นสหรัฐฯ", "หุ้นฮ่องกง", "หุ้นจีน A", "สินทรัพย์ดิจิทัล", "ฟิวเจอร์ส", "เงินตราต่างประเทศ",
    ),
    "vi": (
        "Dữ liệu đến", "Giá", "Hành động", "Diễn biến giá", "nến", "Hỗ trợ", "Kháng cự",
        "Kịch bản và điều kiện", "Kịch bản", "Mục tiêu tham khảo", "Trọng số", "Chỉ theo dõi · Không khuyến nghị vào lệnh",
        "Nguồn", "Giới hạn dữ liệu", "Chỉ số", "Giá trị", "Nhà cung cấp", "Ngày",
        "Cổ phiếu Mỹ", "Cổ phiếu Hồng Kông", "Cổ phiếu hạng A", "Tài sản số", "Hợp đồng tương lai", "Ngoại hối",
    ),
}


_OPTIONS = {
    "en": ("Options", "Expiry", "Implied range (±1σ)", "IV percentile", "days"),
    "zh-CN": ("期权数据", "到期日", "隐含波动区间（±1σ）", "IV 历史分位", "天"),
    "zh-TW": ("期權資料", "到期日", "隱含波動區間（±1σ）", "IV 歷史分位", "天"),
    "ja": ("オプション", "満期日", "予想変動範囲（±1σ）", "IV パーセンタイル", "日"),
    "ko": ("옵션", "만기일", "내재 변동 범위 (±1σ)", "IV 백분위", "일"),
    "de": ("Optionen", "Verfall", "Implizite Spanne (±1σ)", "IV-Perzentil", "Tage"),
    "fr": ("Options", "Échéance", "Fourchette implicite (±1σ)", "Centile de VI", "jours"),
    "ru": ("Опционы", "Экспирация", "Ожидаемый диапазон (±1σ)", "Процентиль IV", "дн."),
    "ar": ("الخيارات", "الاستحقاق", "النطاق الضمني (±1σ)", "المئين للتقلب الضمني", "يوم"),
    "th": ("ออปชัน", "วันหมดอายุ", "ช่วงราคาโดยนัย (±1σ)", "เปอร์เซ็นไทล์ IV", "วัน"),
    "vi": ("Quyền chọn", "Đáo hạn", "Biên độ hàm ý (±1σ)", "Phân vị IV", "ngày"),
}


def publication_labels(locale: str) -> dict[str, str]:
    labels = dict(zip(_KEYS, _LABELS.get(locale, _LABELS["en"]), strict=True))
    labels.update(zip(("options", "expiry", "implied_range", "iv_percentile", "days"),
                      _OPTIONS.get(locale, _OPTIONS["en"]), strict=True))
    labels["close"] = _CLOSE.get(locale, _CLOSE["en"])
    labels["reference"] = _REFERENCE.get(locale, _REFERENCE["en"])
    labels["partial"] = _PARTIAL.get(locale, _PARTIAL["en"])
    if locale in {"zh-CN", "zh-TW"}:
        labels.update({
            "fundamental": "基本面",
            "news_sentiment": "新闻与情绪" if locale == "zh-CN" else "新聞與情緒",
            "sentiment": "市场情绪" if locale == "zh-CN" else "市場情緒",
            "macro": "宏观环境" if locale == "zh-CN" else "宏觀環境",
            "market_specific": "市场特征" if locale == "zh-CN" else "市場特徵",
            "crypto_market_structure": "加密市场结构" if locale == "zh-CN" else "加密市場結構",
            "futures_curve_positioning": "期货曲线与持仓结构" if locale == "zh-CN" else "期貨曲線與持倉結構",
            "market_cap": "市值",
            "revenue_growth": "营收增速" if locale == "zh-CN" else "營收增速",
            "insider_activity": "内部人交易" if locale == "zh-CN" else "內部人交易",
            "southbound_flow": "南向资金流" if locale == "zh-CN" else "南向資金流",
            "northbound_flow": "北向资金流" if locale == "zh-CN" else "北向資金流",
            "margin_financing": "融资融券" if locale == "zh-CN" else "融資融券",
            "cn_macro": "中国宏观数据" if locale == "zh-CN" else "中國宏觀資料",
            "insufficient_coverage": "部分数据缺失" if locale == "zh-CN" else "部分資料缺失",
            "stale_data": "部分数据非最新" if locale == "zh-CN" else "部分資料非最新",
            "news_content_limited": "新闻正文有限" if locale == "zh-CN" else "新聞正文有限",
            "financial_statements_unavailable": "未取得财报" if locale == "zh-CN" else "未取得財報",
            "candidate_net_risk_reward_below_one": "备选方案净风险收益比低于 1" if locale == "zh-CN" else "備選方案淨風險收益比低於 1",
            "net_risk_reward_below_one": "净风险收益比低于 1" if locale == "zh-CN" else "淨風險收益比低於 1",
            "gap_risk_not_capped_by_stop": "跳空可能使损失超过止损幅度" if locale == "zh-CN" else "跳空可能使損失超過停損幅度",
        })
    return labels
