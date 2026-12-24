# M2 G5.3.5：ffprobe启动契约不可变加固

Status: **G5.3.5 implemented and locally tested.** `FFProbeLaunch.env`
不再是可被调用方原地修改的普通dict；没有扩大范围。

Code commit: `9c24216d88b5d6e11459e9231cf67d93b2a42d1d`

## 变更

`src/mediastudio/engines/mlt/pcm_ffprobe_contract.py`：

- `FFProbeLaunch`仍是`@dataclass(frozen=True)`；
- `from_executable`现在构造`types.MappingProxyType`作为`env`，写入
  `launch.env[...]`会抛`TypeError`；
- `run()`内部继续使用`dict(self.env)`创建传给subprocess的临时副本，
  不把内部映射暴露成可变对象。

## 测试

`tests/test_pcm_ffprobe_contract.py`新增
`test_ffprobe_contract_environment_is_read_only`：

- 对`launch.env["Path"]`赋值 → `TypeError`；
- 对`launch.env`属性赋值 → `FrozenInstanceError`；
- 修改调用方自己构造的`dict(launch.env)`副本不会改变契约内容。

本地结果：`tests/test_pcm_ffprobe_contract.py` **6 passed**。

没有修改ffprobe命令、env键集合、cwd或S2/S1接线；没有CI运行声明。
