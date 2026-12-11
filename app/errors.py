"""可以安全返回给页面的业务错误，保留同一追踪号，方便从页面定位问题。"""


class AppError(Exception):
    """本项目定义的异常类，继承 Python 内置 Exception。

    调用方 raise AppError(...) 表示当前步骤失败；异常继续向上传递，直到应用注册的处理器接住。
    第四天由 investigation_main.business_error() 将三个公开属性转换成 HTTP 错误响应。
    """

    def __init__(self, code: str, message: str, status: int):
        """参数: code 是业务码，message 是公开提示，status 是 HTTP 状态。返回: 无。"""
        # __init__ 是 Python 创建实例时调用的方法；super() 取得父类行为，初始化异常的说明。
        super().__init__(message)
        # self 指当前异常实例；下面三个属性是本项目添加的，不是 FastAPI 自动生成的字段。
        self.code = code
        self.message = message
        self.status = status
