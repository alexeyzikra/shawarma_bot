# Пример меню шаурмичной (Беларусь, цены в белорусских рублях).
#
# Структура: Категория -> Блюдо -> Размер (у блюда может быть несколько
# вариантов веса/цены). Добавки (сыр, кукуруза и т.д.) — не отдельное блюдо,
# а довесок, который прикрепляется к конкретной позиции при выборе размера
# (сейчас доступны только для категории "shaurma", см. EXTRA_CATEGORIES).
#
# "Шаурма на тарелке с гарниром" (два варианта по 700г с непонятной ценой
# на фото) пока не добавлена — уточните состав/цену и допишите по образцу.

CATEGORIES = [
    {"id": "shaurma", "title": "🌯 Шаурма"},
    {"id": "durum_burger", "title": "🌮 Дурум и бургеры"},
    {"id": "plov", "title": "🍚 Плов"},
    {"id": "hotdog", "title": "🌭 Хот-доги"},
    {"id": "fritur", "title": "🍟 Фритюр"},
    {"id": "bliny", "title": "🥞 Блины"},
    {"id": "napitki", "title": "☕ Напитки"},
]

# В каких категориях можно добавлять добавки к блюду
EXTRA_CATEGORIES = {"shaurma"}


def category_allows_extras(category_id: str) -> bool:
    return category_id in EXTRA_CATEGORIES


DISHES = [
    # --- Шаурма ---
    {"id": 1, "category": "shaurma", "name": "С курицей", "sizes": [
        {"label": "350г", "price": 10.90},
        {"label": "450г", "price": 12.90},
        {"label": "550г", "price": 15.90},
    ]},
    {"id": 2, "category": "shaurma", "name": "Королевская с курицей", "sizes": [
        {"label": "700г", "price": 22.90},
    ]},
    {"id": 3, "category": "shaurma", "name": "С говядиной", "sizes": [
        {"label": "350г", "price": 15.90},
        {"label": "450г", "price": 20.90},
    ]},
    {"id": 4, "category": "shaurma", "name": "Грибная", "sizes": [
        {"label": "450г", "price": 12.90},
        {"label": "550г", "price": 14.90},
    ]},
    {"id": 5, "category": "shaurma", "name": "Терияки", "sizes": [
        {"label": "350г", "price": 12.90},
    ]},
    {"id": 6, "category": "shaurma", "name": "По-восточному с курицей", "sizes": [
        {"label": "400г", "price": 14.90},
        {"label": "500г", "price": 18.90},
    ]},
    {"id": 7, "category": "shaurma", "name": "По-восточному с говядиной", "sizes": [
        {"label": "400г", "price": 17.90},
        {"label": "500г", "price": 22.90},
    ]},
    {"id": 8, "category": "shaurma", "name": "Сырная", "sizes": [
        {"label": "400г", "price": 12.90},
        {"label": "500г", "price": 14.90},
    ]},
    {"id": 9, "category": "shaurma", "name": "Острая", "sizes": [
        {"label": "400г", "price": 12.90},
        {"label": "500г", "price": 14.90},
    ]},
    {"id": 10, "category": "shaurma", "name": "Вегетарианская", "sizes": [
        {"label": "400г", "price": 12.90},
        {"label": "500г", "price": 14.90},
    ]},
    {"id": 11, "category": "shaurma", "name": "Вегетарианская с фалафелем", "sizes": [
        {"label": "400г", "price": 12.90},
        {"label": "500г", "price": 14.90},
    ]},
    {"id": 35, "category": "shaurma", "name": "На тарелке с гарниром", "sizes": [
        {"label": "С курицей", "price": 20.90},
        {"label": "С говядиной", "price": 25.90},
    ]},

    # --- Дурум и бургеры ---
    {"id": 12, "category": "durum_burger", "name": "Дурум мексиканский", "sizes": [
        {"label": "350г", "price": 12.90},
    ]},
    {"id": 13, "category": "durum_burger", "name": "Бургер с курицей", "sizes": [
        {"label": "500г", "price": 12.90},
    ]},
    {"id": 14, "category": "durum_burger", "name": "Бургер с говядиной", "sizes": [
        {"label": "500г", "price": 17.90},
    ]},

    # --- Плов ---
    {"id": 15, "category": "plov", "name": "Плов с курицей", "sizes": [
        {"label": "350г", "price": 10.90},
    ]},
    {"id": 16, "category": "plov", "name": "Плов с говядиной", "sizes": [
        {"label": "350г", "price": 13.40},
    ]},

    # --- Хот-доги ---
    {"id": 17, "category": "hotdog", "name": "Френч-дог", "sizes": [
        {"label": "140г", "price": 7.90},
    ]},
    {"id": 18, "category": "hotdog", "name": "Хот-дог в лаваше", "sizes": [
        {"label": "350г", "price": 7.90},
    ]},

    # --- Фритюр ---
    {"id": 19, "category": "fritur", "name": "Картофель фри", "sizes": [
        {"label": "170г", "price": 7.90},
    ]},
    {"id": 20, "category": "fritur", "name": "Наггетсы", "sizes": [
        {"label": "", "price": 7.90},
    ]},
    {"id": 21, "category": "fritur", "name": "Стрипсы", "sizes": [
        {"label": "", "price": 10.90},
    ]},

    # --- Блины ---
    {"id": 22, "category": "bliny", "name": "С сыром", "sizes": [{"label": "250г", "price": 8.90}]},
    {"id": 23, "category": "bliny", "name": "С грибами", "sizes": [{"label": "250г", "price": 9.90}]},
    {"id": 24, "category": "bliny", "name": "С ветчиной", "sizes": [{"label": "250г", "price": 8.90}]},
    {"id": 25, "category": "bliny", "name": "С курицей", "sizes": [{"label": "250г", "price": 10.90}]},
    {"id": 26, "category": "bliny", "name": "С говядиной", "sizes": [{"label": "250г", "price": 15.90}]},
    {"id": 27, "category": "bliny", "name": "Со сгущёнкой", "sizes": [{"label": "250г", "price": 7.90}]},

    # --- Напитки ---
    {"id": 28, "category": "napitki", "name": "Эспрессо", "sizes": [{"label": "40г", "price": 3.90}]},
    {"id": 29, "category": "napitki", "name": "Американо", "sizes": [{"label": "200г", "price": 4.40}]},
    {"id": 30, "category": "napitki", "name": "Капучино", "sizes": [{"label": "300г", "price": 4.90}]},
    {"id": 31, "category": "napitki", "name": "Латте", "sizes": [{"label": "300г", "price": 4.90}]},
    {"id": 32, "category": "napitki", "name": "Чай чёрный", "sizes": [{"label": "200г", "price": 2.90}]},
    {"id": 33, "category": "napitki", "name": "Чай зелёный", "sizes": [{"label": "200г", "price": 2.90}]},
    {"id": 34, "category": "napitki", "name": "Чай фруктовый", "sizes": [{"label": "200г", "price": 2.90}]},
]

# Добавки — не блюдо, а довесок к позиции (см. category_allows_extras)
EXTRAS = [
    {"id": 1, "name": "Сыр", "price": 2.90},
    {"id": 2, "name": "Кукуруза", "price": 2.90},
    {"id": 3, "name": "Маринованный огурец", "price": 2.90},
    {"id": 4, "name": "Халапеньо", "price": 2.90},
    {"id": 5, "name": "Грибы", "price": 2.90},
    {"id": 6, "name": "Помидор", "price": 2.90},
    {"id": 7, "name": "Картофель фри", "price": 2.90},
]

DISHES_BY_ID = {dish["id"]: dish for dish in DISHES}
CATEGORY_BY_ID = {c["id"]: c for c in CATEGORIES}
EXTRAS_BY_ID = {e["id"]: e for e in EXTRAS}


def dishes_by_category(category_id: str) -> list:
    return [dish for dish in DISHES if dish["category"] == category_id]
