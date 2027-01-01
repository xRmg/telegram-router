from telegram_proxy.menu import MenuUpdater, build_menu
from telegram_proxy.registry import CapabilityRegistry
from tests.helpers import make_capability, make_config


class FakeBot:
    def __init__(self):
        self.calls = []

    async def set_my_commands(self, commands, scope):
        self.calls.append(([command.command for command in commands], scope.chat_id))


class Owner:
    chat_id = 42


def make_registry(*capabilities):
    registry = CapabilityRegistry(redis=None)
    for capability in capabilities:
        registry._capabilities[capability.service_id] = capability
    registry._rebuild_prefix_index()
    return registry


def test_menu_lists_built_in_and_service_commands():
    menu = build_menu(make_config(), make_registry(make_capability()))
    names = [entry.command for entry in menu]
    assert names[:3] == ["help", "capabilities", "configured"]
    assert "ha_lights_on" in names
    assert next(e for e in menu if e.command == "ha_lights_on").description.startswith("HA: ")


def test_menu_leaves_out_names_telegram_refuses():
    commands = [{"name": "x" * 40}, {"name": "dot.name"}, {"name": "ok", "description": "d" * 400}]
    menu = build_menu(make_config(), make_registry(make_capability(commands=commands)))
    assert [entry.command for entry in menu][3:] == ["ha_ok"]
    assert len(menu[-1].description) == 256


async def test_menu_follows_services_and_is_sent_only_on_change():
    registry, bot = make_registry(make_capability()), FakeBot()
    updater = MenuUpdater(bot, make_config(), registry, Owner())
    await updater.update()
    await updater.update()
    assert len(bot.calls) == 1
    assert bot.calls[0][1] == 42
    registry.drop_service("home-automation")
    await updater.update()
    assert bot.calls[1][0] == ["help", "capabilities", "configured"]


async def test_no_menu_without_owner():
    owner, bot = Owner(), FakeBot()
    owner.chat_id = None
    await MenuUpdater(bot, make_config(), make_registry(), owner).update()
    assert bot.calls == []
