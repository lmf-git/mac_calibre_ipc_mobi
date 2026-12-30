from calibre.customize import InterfaceActionBase


class CalibreDiscordRPC(InterfaceActionBase):
    name = "Calibre Discord RPC"
    description = "Native macOS Discord Rich Presence without pypresence"
    supported_platforms = ["osx"]
    author = "lmf"
    version = (0, 1, 0)
    minimum_calibre_version = (6, 0, 0)
    actual_plugin = "calibre_plugins.calibre_discord_rpc.ui:DiscordRPCAction"

    def is_customizable(self):
        return False