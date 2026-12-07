"""Aegra 的图入口（本地与镜像内均位于项目根目录 music_graph.py）。

Aegra 通过配置文件所在目录下的文件路径加载图，且按文件方式加载时相对导入
不可用。因此本入口用绝对包导入，依赖 aegra.json 的 dependencies: ["./agent"]
把 agent/ 加入 sys.path，使 music 成为可导入包（即 agent/music）。

server_graph() 返回未编译的 StateGraph，由 Agent Server 注入自己的
checkpointer 后编译；不要在这里换成会自行初始化 checkpointer 的工厂。
"""

from music.builder import server_graph

__all__ = ["server_graph"]
