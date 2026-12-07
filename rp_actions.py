"""Каталог RP-действий: оригинальные русские команды без префикса «/»."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RPAction:
    slug: str
    aliases: tuple[str, ...]
    emoji: str
    template: str
    category: str
    requires_consent: bool = False


def _a(slug: str, aliases: tuple[str, ...], emoji: str, template: str, category: str, consent: bool = False) -> RPAction:
    return RPAction(slug=slug, aliases=aliases, emoji=emoji, template=template, category=category, requires_consent=consent)


FRIENDSHIP = "Дружба и эмоции"
GIFTS = "Подарки и забота"
ADVENTURE = "Приключения и фэнтези"
MAGIC = "Магия и космос"
FUN = "Весёлые действия"
DARK = "Театральные и фэнтезийные «тёмные» действия"
RELATIONS = "Отношения"

ACTIONS: tuple[RPAction, ...] = (
    # Дружба и эмоции (24)
    _a("hug", ("обнять", "обнимаю", "обнимашки", "hug"), "🤗", "обнимает {target}", FRIENDSHIP),
    _a("pat", ("погладить", "гладить", "pat"), "🖐️", "поглаживает {target} по плечу", FRIENDSHIP),
    _a("high_five", ("дать пять", "дай пять", "пять"), "🙌", "даёт пять {target}", FRIENDSHIP),
    _a("smile", ("улыбнуться", "улыбка", "smile"), "😊", "широко улыбается {target}", FRIENDSHIP),
    _a("support", ("под поддержать", "поддержать", "поддерживаю"), "🤝", "поддерживает {target}", FRIENDSHIP),
    _a("cheer", ("подбодрить", "подбодряю", "cheer"), "📣", "подбадривает {target}", FRIENDSHIP),
    _a("thank", ("поблагодарить", "спасибо", "благодарю"), "🙏", "благодарит {target}", FRIENDSHIP),
    _a("compliment", ("сделать комплимент", "комплимент", "compliment"), "💖", "делает комплимент {target}", FRIENDSHIP),
    _a("forgive", ("простить", "прощаю", "извиниться"), "🕊️", "прощает {target}", FRIENDSHIP),
    _a("comfort", ("успокоить", "успокаиваю", "comfort"), "🍵", "успокаивает {target} тёплым чаем и добрым словом", FRIENDSHIP),
    _a("listen", ("послушать", "послушай", "listen"), "👂", "внимательно слушает {target}", FRIENDSHIP),
    _a("encourage", ("вдохновить", "вдохновляю", "encourage"), "✨", "вдохновляет {target}", FRIENDSHIP),
    _a("cheers", ("чокиться", "чок", "cheers"), "🥂", "чокается с {target}", FRIENDSHIP),
    _a("wave", ("помахать", "машет", "wave"), "👋", "машет {target} рукой", FRIENDSHIP),
    _a("bow", ("поклониться", "поклон", "bow"), "🎩", "учтиво кланяется {target}", FRIENDSHIP),
    _a("applaud", ("аплодировать", "хлопает", "applaud"), "👏", "аплодирует {target}", FRIENDSHIP),
    _a("laugh", ("рассмешить", "рассмешил", "laugh"), "😄", "рассмешил {target}", FRIENDSHIP),
    _a("miss", ("скучать", "скучаю", "miss"), "🌙", "скучает по {target} и шлёт привет звёздам", FRIENDSHIP),
    _a("rejoice", ("порадоваться", "радуюсь", "rejoice"), "🎉", "радуется вместе с {target}", FRIENDSHIP),
    _a("encourage_win", ("пожелать удачи", "удачи", "good luck"), "🍀", "желает удачи {target}", FRIENDSHIP),
    _a("secret_promise", ("дать обещание", "обещаю", "promise"), "🤞", "даёт дружеское обещание {target}", FRIENDSHIP),
    _a("kind_look", ("посмотреть с теплом", "взгляд", "look"), "👀", "с теплом смотрит на {target}", FRIENDSHIP),
    _a("joy_jump", ("прыгнуть от радости", "прыгает", "jump"), "🦘", "прыгает от радости вместе с {target}", FRIENDSHIP),
    _a("friendship_circle", ("дружеский круг", "круг друзей", "circle"), "⭕", "собирает дружеский круг вокруг {target}", FRIENDSHIP),
    # Подарки и забота (18)
    _a("gift_flower", ("подарить цветок", "цветок", "flower"), "🌹", "дарит {target} цветок", GIFTS),
    _a("gift_coffee", ("угостить кофе", "кофе", "coffee"), "☕", "угощает {target} кофе", GIFTS),
    _a("gift_tea", ("угостить чаем", "чай", "tea"), "🍵", "заваривает чай для {target}", GIFTS),
    _a("gift_cake", ("угостить десертом", "десерт", "торт", "cake"), "🍰", "угощает {target} десертом", GIFTS),
    _a("gift_book", ("подарить книгу", "книга", "book"), "📚", "дарит {target} интересную книгу", GIFTS),
    _a("gift_star", ("подарить звезду", "звезда", "star"), "⭐", "дарит {target} бумажную звезду", GIFTS),
    _a("gift_candle", ("подарить свечу", "свеча", "candle"), "🕯️", "дарит {target} тёплую свечу", GIFTS),
    _a("gift_scrapbook", ("сделать альбом", "альбом", "scrapbook"), "📖", "собирает для {target} альбом совместных моментов", GIFTS),
    _a("gift_scarf", ("укрыть пледом", "плед", "blanket"), "🧣", "укрывает {target} пледом", GIFTS),
    _a("gift_snacks", ("угостить печеньем", "печенье", "cookies"), "🍪", "угощает {target} печеньем", GIFTS),
    _a("gift_letter", ("написать записку", "записка", "note"), "💌", "пишет тёплую записку для {target}", GIFTS),
    _a("gift_memory", ("подарить воспоминание", "воспоминание", "memory"), "🧭", "дарит {target} карту совместного приключения", GIFTS),
    _a("share_umbrella", ("поделиться зонтом", "зонт", "umbrella"), "☂️", "делит зонт с {target}", GIFTS),
    _a("carry_bags", ("помочь донести", "нести сумки", "help carry"), "👜", "помогает {target} донести сумки", GIFTS),
    _a("make_tea_bed", ("принести чай", "чай в постель", "tea in bed"), "🍯", "приносит {target} чай с мёдом", GIFTS),
    _a("gift_rocket", ("подарить модель ракеты", "ракета модель", "model rocket"), "🚀", "дарит {target} модель ракеты", GIFTS),
    _a("gift_kite", ("запустить воздушного змея", "змей", "kite"), "🪁", "запускает воздушного змея вместе с {target}", GIFTS),
    _a("gift_compass", ("подарить компас", "компас", "compass"), "🧭", "дарит {target} надёжный компас", GIFTS),
    # Приключения и фэнтези (22)
    _a("adventure_invite", ("позвать в приключение", "позвать на приключение", "приключение", "adventure"), "🗺️", "зовёт {target} в приключение", ADVENTURE),
    _a("go_adventure", ("отправиться в приключение", "в приключение", "go adventure"), "🎒", "отправляется в приключение вместе с {target}", ADVENTURE),
    _a("dragon_call", ("вызвать дракона", "дракон", "dragon"), "🐉", "вызывает дружелюбного дракона для {target}", ADVENTURE),
    _a("portal_open", ("открыть портал", "портал", "portal"), "🌀", "открывает портал для {target}", ADVENTURE),
    _a("knight", ("стать рыцарем", "рыцарь", "knight"), "🛡️", "становится рыцарем и прикрывает {target}", ADVENTURE),
    _a("quest", ("отправиться в квест", "квест", "quest"), "🔎", "идёт в квест вместе с {target}", ADVENTURE),
    _a("treasure_hunt", ("искать сокровища", "сокровища", "treasure"), "💎", "ищет сокровища вместе с {target}", ADVENTURE),
    _a("sail", ("отправиться в плавание", "плавание", "sail"), "⛵", "поднимает парус вместе с {target}", ADVENTURE),
    _a("mountain", ("взойти на гору", "гора", "mountain"), "🏔️", "взбирается на гору вместе с {target}", ADVENTURE),
    _a("forest_walk", ("прогуляться по лесу", "лес", "forest walk"), "🌲", "гуляет по волшебному лесу с {target}", ADVENTURE),
    _a("castle_visit", ("пойти в замок", "замок", "castle"), "🏰", "ведёт {target} в сказочный замок", ADVENTURE),
    _a("magic_train", ("поехать на волшебном поезде", "поезд", "magic train"), "🚂", "сажает {target} в волшебный поезд", ADVENTURE),
    _a("hot_air_balloon", ("полететь на шаре", "воздушный шар"), "🎈", "летит на воздушном шаре вместе с {target}", ADVENTURE),
    _a("island", ("поехать на остров", "остров", "island"), "🏝️", "плывёт с {target} к солнечному острову", ADVENTURE),
    _a("cave_explore", ("исследовать пещеру", "пещера", "cave"), "🔦", "исследует пещеру вместе с {target}", ADVENTURE),
    _a("map", ("составить карту", "карта местности", "map"), "🗺️", "рисует карту приключений для {target}", ADVENTURE),
    _a("campfire", ("разжечь костёр", "костёр", "campfire"), "🔥", "разжигает костёр рядом с {target}", ADVENTURE),
    _a("stargazing", ("смотреть на звёзды", "звёзды", "stargazing"), "🌌", "смотрит на звёзды вместе с {target}", ADVENTURE),
    _a("parade", ("устроить парад", "парад", "parade"), "🎺", "устраивает парад в честь {target}", ADVENTURE),
    _a("time_walk", ("прогуляться во времени", "путешествие во времени", "time walk"), "⏳", "гуляет по эпохам вместе с {target}", ADVENTURE),
    _a("secret_base", ("построить секретную базу", "база", "secret base"), "🏕️", "строит уютную секретную базу вместе с {target}", ADVENTURE),
    _a("rainbow_hunt", ("искать радугу", "радуга", "rainbow"), "🌈", "охотится за радугой вместе с {target}", ADVENTURE),
    # Магия и космос (20)
    _a("space_trip", ("отправиться в космос", "в космос", "space trip"), "🚀", "отправляется в космос вместе с {target}", MAGIC),
    _a("magic_sparkles", ("наколдовать блёстки", "блёстки", "sparkles"), "✨", "наколдовывает блёстки вокруг {target}", MAGIC),
    _a("wand_wave", ("взмахнуть палочкой", "палочка", "wand"), "🪄", "взмахивает волшебной палочкой для {target}", MAGIC),
    _a("levitate", ("левитировать", "левитация", "levitate"), "🎈", "поднимает {target} в лёгкую левитацию", MAGIC),
    _a("moon_ride", ("покататься на луне", "луна", "moon ride"), "🌙", "катается по лунным дорожкам вместе с {target}", MAGIC),
    _a("star_wish", ("загадать звезду", "желание звезде", "star wish"), "🌠", "загадывает желание вместе с {target}", MAGIC),
    _a("comet", ("прокатиться на комете", "комета", "comet"), "☄️", "летит на комете вместе с {target}", MAGIC),
    _a("planet_visit", ("посетить планету", "планета", "planet"), "🪐", "посещает новую планету вместе с {target}", MAGIC),
    _a("orbit_dance", ("танцевать на орбите", "орбита", "orbit dance"), "🛰️", "танцует на орбите вместе с {target}", MAGIC),
    _a("crystal", ("показать кристалл", "кристалл", "crystal"), "🔮", "показывает {target} светящийся кристалл", MAGIC),
    _a("magic_bubbles", ("создать волшебные пузыри", "пузыри", "bubbles"), "🫧", "создаёт волшебные пузыри вокруг {target}", MAGIC),
    _a("rainbow_dust", ("посыпать радужной пыльцой", "пыльца", "rainbow dust"), "🌈", "посыпает {target} радужной пыльцой", MAGIC),
    _a("invisibility_cloak", ("надеть плащ-невидимку", "плащ", "cloak"), "🧥", "накрывает {target} плащом-невидимкой для игры в прятки", MAGIC),
    _a("time_freeze_party", ("остановить время для праздника", "время остановить", "time freeze"), "⏸️", "останавливает время для праздника с {target}", MAGIC),
    _a("teleport_picnic", ("телепортироваться на пикник", "телепорт", "teleport picnic"), "🧺", "телепортируется с {target} на пикник", MAGIC),
    _a("magic_trick", ("показать фокус", "фокус", "magic trick"), "🎩", "показывает фокус для {target}", MAGIC),
    _a("wand_duel_friendly", ("устроить волшебную дуэль", "волшебная дуэль", "magic duel"), "✨", "устраивает дружескую волшебную дуэль с {target}", MAGIC),
    _a("constellation", ("назвать созвездие", "созвездие", "constellation"), "⭐", "называет созвездие в честь {target}", MAGIC),
    _a("rocket_wave", ("помахать с ракеты", "ракета машет", "rocket wave"), "👋", "машет {target} с борта ракеты", MAGIC),
    _a("galaxy_postcard", ("отправить открытку с орбиты", "открытка с орбиты", "space postcard"), "📮", "отправляет {target} открытку с орбиты", MAGIC),
    # Весёлые действия (20)
    _a("dance", ("танцевать", "станцевать", "dance"), "💃", "танцует вместе с {target}", FUN),
    _a("sing", ("спеть песню", "петь", "sing"), "🎤", "поёт песню для {target}", FUN),
    _a("fireworks", ("устроить фейерверк", "фейерверк", "fireworks"), "🎆", "устраивает фейерверк для {target}", FUN),
    _a("joke", ("рассказать шутку", "шутка", "joke"), "😂", "рассказывает шутку {target}", FUN),
    _a("tickle", ("пощекотать", "щекотка", "tickle"), "🤭", "легонько щекочет {target}", FUN),
    _a("hide_seek", ("играть в прятки", "прятки", "hide and seek"), "🙈", "играет в прятки с {target}", FUN),
    _a("tag_game", ("играть в догонялки", "догонялки", "tag game"), "🏃", "играет в догонялки с {target}", FUN),
    _a("balloon", ("надуть шарик", "шарик", "balloon"), "🎈", "надувает шарик для {target}", FUN),
    _a("bubble_party", ("устроить пузырьковую вечеринку", "пузырьки", "bubble party"), "🫧", "устраивает пузырьковую вечеринку с {target}", FUN),
    _a("silly_hat", ("надеть смешную шляпу", "шляпа", "silly hat"), "🎩", "надевает смешную шляпу вместе с {target}", FUN),
    _a("karaoke", ("петь караоке", "караоке", "karaoke"), "🎶", "поёт караоке вместе с {target}", FUN),
    _a("board_game", ("играть в настольную игру", "настольная игра", "board game"), "🎲", "играет в настольную игру с {target}", FUN),
    _a("picnic", ("устроить пикник", "пикник", "picnic"), "🧺", "устраивает пикник вместе с {target}", FUN),
    _a("kite_fly", ("запустить змея", "воздушный змей", "fly kite"), "🪁", "запускает змея вместе с {target}", FUN),
    _a("snowball", ("играть в снежки", "снежки", "snowball"), "☃️", "играет в снежки с {target}", FUN),
    _a("water_fight", ("устроить водную игру", "водные игры", "water fight"), "💦", "устраивает лёгкую водную игру с {target}", FUN),
    _a("costume_party", ("устроить костюмированную вечеринку", "костюмы", "costume party"), "🎭", "устраивает костюмированную вечеринку с {target}", FUN),
    _a("talent_show", ("показать талант", "талант-шоу", "talent show"), "🌟", "показывает талант {target}", FUN),
    _a("dance_circle", ("вести хоровод", "хоровод", "dance circle"), "💫", "ведёт хоровод вместе с {target}", FUN),
    _a("surprise_party", ("устроить сюрприз", "сюрприз", "surprise"), "🎁", "устраивает сюрприз для {target}", FUN),
    # Театральные и фэнтезийные «тёмные» действия (14)
    _a("playful_curse", ("наложить шутливое проклятие", "шутливое проклятие", "playful curse"), "🔮", "накладывает шутливое проклятие блёстками на {target}", DARK),
    _a("ghost", ("стать призраком", "призрак", "ghost"), "👻", "становится дружественным призраком рядом с {target}", DARK),
    _a("portal_dark", ("открыть тёмный портал", "тёмный портал", "dark portal"), "🕳️", "открывает театральный портал для {target}", DARK),
    _a("dragon_friend", ("приручить дракона", "дракон друг", "tame dragon"), "🐲", "приручает бумажного дракона вместе с {target}", DARK),
    _a("dark_knight", ("стать тёмным рыцарем", "тёмный рыцарь", "dark knight"), "🖤", "наряжается тёмным рыцарем рядом с {target}", DARK),
    _a("shadow_show", ("устроить театр теней", "тени", "shadow show"), "🎭", "устраивает театр теней для {target}", DARK),
    _a("moon_ritual", ("устроить лунный ритуал", "лунный ритуал", "moon ritual"), "🌕", "устраивает лунный ритуал дружбы вместе с {target}", DARK),
    _a("potion_courage", ("сварить зелье смелости", "зелье смелости", "courage potion"), "🧪", "варит искрящееся зелье смелости для {target}", DARK),
    _a("haunted_house", ("устроить дом с привидениями", "дом с привидениями", "haunted house"), "🏚️", "превращает комнату в весёлый дом с привидениями для {target}", DARK),
    _a("vampire_cosplay", ("надеть плащ графа", "граф вампир костюм", "vampire cosplay"), "🧛", "надевает театральный плащ графа рядом с {target}", DARK),
    _a("werewolf_party", ("устроить лунную вечеринку", "лунная вечеринка", "moon party"), "🐺", "устраивает лунную костюмированную вечеринку с {target}", DARK),
    _a("magic_mirror", ("показать волшебное зеркало", "волшебное зеркало", "magic mirror"), "🪞", "показывает {target} волшебное зеркало", DARK),
    _a("enchanted_forest", ("завести в зачарованный лес", "зачарованный лес", "enchanted forest"), "🌫️", "ведёт {target} в зачарованный лес", DARK),
    _a("friendly_duel", ("вызвать на дуэль", "дуэль", "duel"), "⚔️", "вызывает {target} на театральную дуэль вежливости", DARK),
    # Отношения (16, с согласием)
    _a("kiss_cheek", ("поцеловать", "поцелуй", "kiss"), "💋", "целует {target} в щёку", RELATIONS, consent=True),
    _a("date_invite", ("пригласить на свидание", "date invite"), "🌹", "приглашает {target} на свидание", RELATIONS, consent=True),
    _a("movie_together", ("посмотреть фильм", "фильм вместе", "movie together"), "🎬", "приглашает {target} посмотреть фильм", RELATIONS, consent=True),
    _a("walk_together", ("прогуляться", "прогулка вместе", "walk together"), "🚶", "приглашает {target} на прогулку", RELATIONS, consent=True),
    _a("trip_together", ("отправиться в путешествие", "путешествие вместе", "trip together"), "✈️", "приглашает {target} отправиться в путешествие", RELATIONS, consent=True),
    _a("photo_together", ("сделать фото", "фото вместе", "photo together"), "📸", "предлагает {target} сделать совместное фото", RELATIONS, consent=True),
    _a("dedicate_song", ("посвятить песню", "песня для", "dedicate song"), "🎵", "посвящает песню {target}", RELATIONS, consent=True),
    _a("sleep_picnic", ("уснуть рядом", "отдохнуть рядом", "rest nearby"), "💤", "устраивается рядом с {target} на пикник и мирно засыпает", RELATIONS, consent=True),
    _a("hold_hands", ("взять за руку", "за руку", "hold hands"), "🤝", "берёт {target} за руку", RELATIONS, consent=True),
    _a("dance_close", ("потанцевать вдвоём", "медленный танец", "slow dance"), "💃", "приглашает {target} на медленный танец", RELATIONS, consent=True),
    _a("stargaze_together", ("смотреть звёзды вместе", "звёзды вдвоём", "stargaze together"), "🌟", "приглашает {target} смотреть звёзды", RELATIONS, consent=True),
    _a("picnic_date", ("устроить пикник вдвоём", "пикник вдвоём", "picnic date"), "🧺", "приглашает {target} на пикник вдвоём", RELATIONS, consent=True),
    _a("gift_heart", ("подарить сердечко", "сердечко", "heart gift"), "💛", "дарит {target} сердечко", RELATIONS, consent=True),
    _a("promise_walk", ("пообещать прогулку", "обещание прогулки", "promise walk"), "🌿", "обещает {target} прогулку на рассвете", RELATIONS, consent=True),
    _a("favorite_place", ("показать любимое место", "любимое место", "favorite place"), "🌸", "показывает {target} своё любимое место", RELATIONS, consent=True),
    _a("shared_dream", ("рассказать мечту", "общая мечта", "shared dream"), "💭", "делится мечтой с {target}", RELATIONS, consent=True),
)


def normalize_action_text(text: str) -> str:
    normalized = " ".join(str(text or "").strip().casefold().split())
    return normalized.rstrip(".!?,")


ACTION_BY_ALIAS: dict[str, RPAction] = {}
for _action in ACTIONS:
    for _alias in _action.aliases:
        ACTION_BY_ALIAS[normalize_action_text(_alias)] = _action

CATEGORIES: tuple[str, ...] = (
    FRIENDSHIP,
    GIFTS,
    ADVENTURE,
    MAGIC,
    FUN,
    DARK,
    RELATIONS,
)
