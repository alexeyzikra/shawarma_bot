"""Меню одной точки: читаем из menu.toml и строго проверяем.

Цены внутри программы хранятся в копейках (целым числом). Дробные числа
накапливают ошибку округления (0.1 + 0.2 != 0.3), а для денег и статистики
это недопустимо. В файле меню цена остаётся обычной: 12.50.
"""

import tomllib
from dataclasses import dataclass
from pathlib import Path


class ConfigError(Exception):
    """Ошибка в файлах настройки. Текст сообщения должен быть понятен человеку."""


# Telegram запрещает callback_data (скрытые данные кнопки) длиннее 64 байт.
MAX_CALLBACK_BYTES = 64
# Клавиатура в Telegram ограничена 100 кнопками, запас оставляем на навигацию.
MAX_DISHES_IN_CATEGORY = 90


@dataclass(frozen=True)
class Size:
    label: str
    price: int  # копейки


@dataclass(frozen=True)
class Dish:
    id: int
    category: str
    name: str
    sizes: tuple[Size, ...]


@dataclass(frozen=True)
class Extra:
    id: int
    name: str
    price: int  # копейки


@dataclass(frozen=True)
class Category:
    id: str
    title: str
    # Какие добавки можно выбрать к блюдам этой категории, в порядке показа клиенту.
    extra_ids: tuple[int, ...] = ()

    @property
    def allows_extras(self) -> bool:
        return bool(self.extra_ids)


@dataclass(frozen=True)
class Menu:
    categories: dict[str, Category]
    dishes: dict[int, Dish]
    extras: dict[int, Extra]

    def dishes_in(self, category_id: str) -> list[Dish]:
        return [dish for dish in self.dishes.values() if dish.category == category_id]

    def extras_for(self, dish_id: int) -> list[Extra]:
        """Добавки, которые можно выбрать к этому блюду."""
        category = self.categories[self.dishes[dish_id].category]
        return [self.extras[extra_id] for extra_id in category.extra_ids]

    def extra_allowed(self, dish_id: int, extra_id: int) -> bool:
        dish = self.dishes.get(dish_id)
        return dish is not None and extra_id in self.categories[dish.category].extra_ids

    def extra_label(self, extra_id: int) -> str:
        """Название добавки для персонала.

        Если в меню две добавки с одним названием (грибы к шаурме за 1,80 и к блинам
        за 1,30), в стоп-листе их иначе не различить: дописываем, к чему они.
        """
        extra = self.extras[extra_id]
        if sum(other.name == extra.name for other in self.extras.values()) == 1:
            return extra.name
        where = [category.title for category in self.categories.values() if extra_id in category.extra_ids]
        return f"{extra.name} ({', '.join(where)})" if where else extra.name


def _to_kopecks(value, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ConfigError(f"{where}: цена должна быть неотрицательным числом, а указано {value!r}")
    return round(value * 100)


def _require(item: dict, key: str, kind: type, where: str):
    if key not in item:
        raise ConfigError(f"{where}: не указано поле «{key}»")
    value = item[key]
    if not isinstance(value, kind) or isinstance(value, bool):
        raise ConfigError(f"{where}: поле «{key}» имеет неверный тип ({value!r})")
    if isinstance(value, str) and not value.strip():
        raise ConfigError(f"{where}: поле «{key}» пустое")
    return value


def _check_keys(item: dict, allowed: set[str], where: str) -> None:
    unknown = set(item) - allowed
    if unknown:
        raise ConfigError(f"{where}: неизвестные поля {sorted(unknown)} (опечатка?)")


def parse_menu(raw: dict) -> Menu:
    _check_keys(raw, {"category", "dish", "extra"}, "menu.toml")

    categories: dict[str, Category] = {}
    # Добавки описаны в файле после категорий, поэтому сначала только запоминаем, что указано.
    extras_setting: dict[str, object] = {}
    for item in raw.get("category", []):
        where = f"категория {item.get('id', '?')}"
        _check_keys(item, {"id", "title", "extras"}, where)
        category_id = _require(item, "id", str, where)
        if ":" in category_id:
            raise ConfigError(f"{where}: в id нельзя использовать двоеточие")
        if category_id in categories:
            raise ConfigError(f"{where}: такой id уже есть")
        categories[category_id] = Category(id=category_id, title=_require(item, "title", str, where))
        extras_setting[category_id] = item.get("extras", False)
    if not categories:
        raise ConfigError("в меню нет ни одной категории")

    dishes: dict[int, Dish] = {}
    for item in raw.get("dish", []):
        where = f"блюдо {item.get('id', '?')}"
        _check_keys(item, {"id", "category", "name", "sizes"}, where)
        dish_id = _require(item, "id", int, where)
        if dish_id in dishes:
            raise ConfigError(f"{where}: такой id уже есть")
        category_id = _require(item, "category", str, where)
        if category_id not in categories:
            raise ConfigError(f"{where}: нет категории «{category_id}»")
        raw_sizes = _require(item, "sizes", list, where)
        if not raw_sizes:
            raise ConfigError(f"{where}: нужен хотя бы один размер")
        sizes = []
        for raw_size in raw_sizes:
            _check_keys(raw_size, {"label", "price"}, where)
            label = raw_size.get("label", "")
            if len(raw_sizes) > 1 and not label:
                raise ConfigError(f"{where}: если размеров несколько, у каждого нужна подпись")
            sizes.append(Size(label=label, price=_to_kopecks(raw_size.get("price"), where)))
        dishes[dish_id] = Dish(
            id=dish_id,
            category=category_id,
            name=_require(item, "name", str, where),
            sizes=tuple(sizes),
        )
    if not dishes:
        raise ConfigError("в меню нет ни одного блюда")

    extras: dict[int, Extra] = {}
    for item in raw.get("extra", []):
        where = f"добавка {item.get('id', '?')}"
        _check_keys(item, {"id", "name", "price"}, where)
        extra_id = _require(item, "id", int, where)
        if extra_id in extras:
            raise ConfigError(f"{where}: такой id уже есть")
        extras[extra_id] = Extra(
            id=extra_id,
            name=_require(item, "name", str, where),
            price=_to_kopecks(item.get("price"), where),
        )

    for category_id, setting in extras_setting.items():
        categories[category_id] = Category(
            id=category_id,
            title=categories[category_id].title,
            extra_ids=_category_extras(setting, extras, f"категория {category_id}"),
        )

    menu = Menu(categories=categories, dishes=dishes, extras=extras)
    _check_telegram_limits(menu)
    return menu


def _category_extras(setting: object, extras: dict[int, Extra], where: str) -> tuple[int, ...]:
    """Поле extras у категории: true — все добавки, false — никаких, [1, 2, 5] — только эти."""
    if setting is True:
        return tuple(extras)
    if setting is False:
        return ()
    if not isinstance(setting, list) or not all(isinstance(x, int) and not isinstance(x, bool) for x in setting):
        raise ConfigError(f"{where}: поле «extras» — это true, false или список id добавок, например [1, 2, 5]")
    if len(set(setting)) != len(setting):
        raise ConfigError(f"{where}: в «extras» добавка указана дважды")
    unknown = [extra_id for extra_id in setting if extra_id not in extras]
    if unknown:
        raise ConfigError(f"{where}: в «extras» указаны добавки, которых нет в меню: {unknown}")
    return tuple(setting)


def _check_telegram_limits(menu: Menu) -> None:
    """Ловим при запуске то, что иначе сломалось бы у клиента в момент заказа."""
    for category in menu.categories.values():
        if len(f"st:c:{category.id}".encode()) > MAX_CALLBACK_BYTES:
            raise ConfigError(f"категория «{category.id}»: слишком длинный id")
        if not menu.dishes_in(category.id):
            raise ConfigError(f"категория «{category.id}» пустая")
        if len(menu.dishes_in(category.id)) > MAX_DISHES_IN_CATEGORY:
            raise ConfigError(f"в категории «{category.id}» больше {MAX_DISHES_IN_CATEGORY} блюд")

    for dish in menu.dishes.values():
        # Худший случай: клиент выбрал все добавки категории.
        chosen = ",".join(str(extra_id) for extra_id in sorted(menu.categories[dish.category].extra_ids))
        longest = f"remove:{dish.id}:{len(dish.sizes) - 1}:{chosen}"
        if len(longest.encode()) > MAX_CALLBACK_BYTES:
            raise ConfigError(
                f"блюдо {dish.id}: слишком много добавок для кнопки Telegram "
                f"({len(longest.encode())} байт при лимите {MAX_CALLBACK_BYTES})"
            )


def load_menu(path: Path) -> Menu:
    try:
        with path.open("rb") as file:
            raw = tomllib.load(file)
    except FileNotFoundError:
        raise ConfigError(f"нет файла {path.name}") from None
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"{path.name}: ошибка в синтаксисе: {error}") from None
    return parse_menu(raw)
