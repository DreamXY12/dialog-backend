# dialog后端说明

## 总体环境说明

该后端采用的是FastAPI，MySQL（在aws RDS里面），redis，python3.11，其他配置请看requirements.txt。

## 安装步骤

在linux上把项目下载到对应文件夹后，创建一个python虚拟环境，在这个python虚拟环境中运行如下命令：
***pip install -r requirements.txt***

安装时可能会出现numpy版本警告，因为sensevoice-onnx要1.24.4，但requirements.txt里面是1.26.4，整个sensevoice只能用1.x版本的numpy

虽然在安装sensevoice-onnx时提示版本过高，但实测没问题，1.26.4的numpy是其他库需要的。

## 数据库连接说明

在数据库连接文件sql/start.py中，设置了不同的数据库连接，默认是连接aws rds的，如果在本地进行部署测试，可以将if ISLOCALDEV=="0" 修改为 if ISLOCALDEV=="1"

数据库连接参数是在AWS的Parameter Store 中设置的，后端代码直接通过key读取对应的value，详情请看sql/start.py中的代码。

如果是本地部署，可以自行设置密码和数据库名。也可以通过获取AWS上的数据库参数，在本地数据库中设置一样的数据名和密码。

## 启动（Linux）

为了能在linux挂起后端程序，于是使用tmux来分离。通过tmux创建一个新会话，然后在这个会话中进入之前创建的python虚拟环境中。

执行如下命令：***python -m uvicorn main:app --host 0.0.0.0 --port 8000***

如果没有报错就说明后端框架正式启动了。启动成功后，退出tmux会话环境就行了。

## 启动（本地windows）

直接在编译环境设置好后，利用编译器（例如pycharm）直接启动就好了。