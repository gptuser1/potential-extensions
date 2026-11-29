"""主题包占位入口。

主题包只是 CSS，没有逻辑、没有权限。保留空的 setup 是为了沿用现有装载流程
（manifest 校验要求 entry 存在），不需要在这里写任何东西。
"""


def setup(ctx):
    pass
