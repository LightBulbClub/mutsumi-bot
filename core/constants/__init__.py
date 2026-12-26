# Some definitions that should be hardcoded in the project for avoiding circular imports.
# We define the necessary constants here, and then import them into the corresponding module.
# In this meantime, avoid to import something from somewhere else here if it's not necessary.

import os

from .default import *
from .exceptions import *
from .info import *
from .path import *
from .version import *

ascii_art = r"""
           _              _   ____        _
     /\   | |            (_) |  _ \      | |
    /  \  | | ____ _ _ __ _  | |_) | ___ | |_
   / /\ \ | |/ / _` | '__| | |  _ < / _ \| __|
  / ____ \|   < (_| | |  | | | |_) | (_) | |_
 /_/    \_\_|\_\__,_|_|  |_| |____/ \___/ \__|
"""
config_filename = "config.toml"
dev_mode = str(os.getenv("DEV_MODE")).lower() == "true"
# 守护进程为每个 Peer 子进程生成的一次性凭据通过该环境变量下发，不写入配置文件。
PEER_SECRET_ENV = "AKARI_JOBQUEUE_PEER_SECRET"
