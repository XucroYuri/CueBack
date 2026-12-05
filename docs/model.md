# 本地 EmbeddingGemma 2

CueBack 的语义检索使用 LiteRT-LM Python API 的 `EmbeddingEngine` 和 EmbeddingGemma 2 740M 多模态权重。默认请求 CPU 后端。设备和运行时支持 GPU 时，可以显式选择 GPU 后端。准备好权重、Python 运行时与 FFmpeg 后，启动、编码和检索都可断网运行。[官方 740M 权重](https://huggingface.co/litert-community/embeddinggemma-2-740m-litert-lm) · [LiteRT-LM Python API](https://github.com/google-ai-edge/LiteRT-LM/blob/v0.20.0/python/litert_lm/embedding_engine.py)

## 准备权重与运行时

在仓库根目录执行。需要 `uv`、`curl`、`sha256sum`，以及可通过 `PATH` 找到的 `ffmpeg` 和 `ffprobe`。本机实测 Python 3.12.15、FFmpeg 8.0.1 和 LiteRT-LM API 0.20.0。模型、虚拟环境和安装缓存都在工作区外。[模型依赖](../requirements-model.txt) · [官方 Python wheels](https://pypi.org/project/litert-lm-api/0.20.0/#files)

```sh
cache_dir="${XDG_CACHE_HOME:-$HOME/.cache}/cueback-embeddinggemma2"
model="$cache_dir/embeddinggemma-2-740m.litertlm"
revision=66011bd4f00a8b36a1d3c4ae7bf908b4891b4881
sha256=e7a8a2204b91e0f96e92960e84a09a89212e1633dcb7575a9bf3378b4df77f4c
hf_base="${CUEBACK_HF_BASE:-https://huggingface.co}"
mkdir -p "$cache_dir"

uv venv --python 3.12 "$cache_dir/venv"
UV_CACHE_DIR="$cache_dir/uv-cache" uv pip install --python "$cache_dir/venv/bin/python" \
  --default-index https://pypi.org/simple -r requirements-model.txt

if [ ! -f "$model" ]; then
  curl --fail --show-error --location --continue-at - \
    --output "$model.part" \
    "$hf_base/litert-community/embeddinggemma-2-740m-litert-lm/resolve/$revision/embeddinggemma-2-740m.litertlm?download=true" &&
  printf '%s  %s\n' "$sha256" "$model.part" | sha256sum -c - &&
  mv -- "$model.part" "$model"
fi
printf '%s  %s\n' "$sha256" "$model" | sha256sum -c -
```

该通用权重为 484,622,336 字节。本机直连 Hugging Face 失败，使用 `export CUEBACK_HF_BASE=https://hf-mirror.com` 后下载并通过同一 SHA-256 校验。Linux x86-64 的官方 API wheel 为 28,668,953 字节，隔离环境安装后约占 71 MiB。部署已有机器时也可导入校验过的本地权重和对应平台的 wheel。[固定权重版本](https://huggingface.co/litert-community/embeddinggemma-2-740m-litert-lm/tree/66011bd4f00a8b36a1d3c4ae7bf908b4891b4881)

## 运行并复验

```sh
"$cache_dir/venv/bin/python" -B -m cueback serve --model "$model"
"$cache_dir/venv/bin/python" -B -m 验证.模型推理 --model "$model"
python3 -B -m unittest discover -s tests -p test_embedding.py -v
```

支持 GPU 的设备可以用 `--model-backend gpu` 启动服务。该选项会向 LiteRT-LM 为主模型、视觉和音频都请求 GPU，已在 Apple M4 上验证。若运行时无法初始化 GPU，服务会报告错误；使用 `--model-backend cpu` 可切回 CPU。CPU 和 GPU 向量分别按指纹保存，首次切换需要重新扫描片库并额外占用向量存储。旧片段数据仍在，切回 CPU 后可继续使用已有的 CPU 向量。不同后端的向量和排序可能不同，请用自己的素材验证结果。

在支持 Bubblewrap 的 Linux 上，可以用只读文件系统和独立网络命名空间运行同一 [合成片验证](../验证/模型推理.py)。脚本使用临时目录生成两段颜色和音调不同的片段，另保存同画面的无音轨对照。它核对维数、单位模长、中文查询的余弦排序、音轨对向量的影响和重复输出，并输出可跨进程核对的向量摘要。

```sh
bwrap --unshare-net --ro-bind / / --dev /dev --proc /proc --tmpfs /tmp -- \
  "$cache_dir/venv/bin/python" -B -m 验证.模型推理 --model "$model"
```

## 编码约定

- `make_encoder(path)` 接受本机 `.litertlm` 普通文件。初始化时核对元数据包含文本、视觉、音频和 768 维嵌入能力。`fingerprint` 覆盖模型文件的完整 SHA-256、LiteRT-LM API 版本、所选后端、CPU 线程设置、FFmpeg/FFprobe 构建标识和预处理。相同内容的权重更换存放目录后指纹保持一致。运行期间应将权重视为不可变文件。
- `encode_query(text)` 接受 UTF-8 长度最多 1,536 字节的非空查询，去除首尾空白并添加官方检索前缀。`encode_clip(path, start_ms, end_ms)` 接受最多 16 秒的半开区间，从第一条非封面视频轨道读取区间内首次呈现的帧，此后每隔至少约 1 秒取下一帧，最多 16 帧。按显示比例缩放到 384×384 并补齐画面，依帧 PTS 生成段内 `MM:SS` 标签。两个入口都返回同一空间的 768 维 L2 单位向量。[模型卡的查询前缀](https://gemma.ai/models/embeddinggemma/model-card-v2/#best-practices) · [官方视频帧时间戳说明](https://huggingface.co/docs/transformers/main/en/model_doc/embedding_gemma2#video-frame-sampling-controls)
- 第一条音轨经 FFmpeg 转为同区间的 16 kHz 单声道 WAV。存在音轨时，采样失败或区间内读不到样本会报错。没有音轨的视频按时序画面编码。LiteRT-LM 将带时间标签的帧和整段 WAV 作为一个内容序列编码，视觉使用 70 token 签名，输入超过 2,048 token 时返回错误。
- 每个编码器串行处理调用并支持 `close()`。目录入库时，探测、取帧和取音频都从同一个已打开的源文件句柄读取，并与目录中的文件身份核对。POSIX 使用 `/dev/fd`，Windows 使用 `fd:`；协议及容器都有限定。子进程受超时、输出字节、轨道数和解码像素限制。帧和音频经内存传输，LiteRT-LM 编译缓存关闭。解码时源片变动、区间内无可解码帧、编解码错误和模型不兼容均会报错。

## 本机实测

使用仓库内原创《站台微光》动态分镜的 5–11.5 秒，实际模型对「男人和女人深情对视，慢慢靠近，即将亲吻」的余弦为 0.7268，对「两个人站在车站互相看着」为 0.7622；同一片段对「两辆赛车在高速公路追逐」为 0.6503，对「一只白色猫睡在沙发上」为 0.6059。用同一条「即将亲吻」查询对三段视频排序时，站台分镜为 0.7268，两段纯色干扰视频为 0.6258 和 0.6209。6.5 秒无声分镜的两次 CPU 编码分别耗时 9.17 和 6.81 秒。此样本只说明该模型在一个原创画面与两段简单干扰上能排序，不证明逐镜头定位或两人接近的时序理解，也不能用来定阈值。其他素材的 Top-K 质量须做盲测。复验：

```sh
"$cache_dir/venv/bin/python" -B -m 验证.剧情查询 --model "$model"
```

完整工作台也通过真实模型复验。以仓库两部原创分镜的预览与续播素材重组片源，补齐站台分镜的前情并追加色条，另加入纯蓝色视频。三部片源均无字幕。输入「男主与女主深情对视，慢慢靠近对方，脸越凑越近，即将吻在一起」时，《站台微光》和《雨夜窗边》依次排在干扰项前。测试验证了起播帧静止、点击起播、在 `00:16.000` 保持暂停、从同一片源续看和切换第二候选。出点来自 16 秒切窗，临吻时刻的精确定位仍需单独评测。

```sh
CUEBACK_TEST_MODEL="$model" CUEBACK_PYTHON="$cache_dir/venv/bin/python" \
  node tests/ui_workbench.mjs
```

时序对照从《站台微光》同一片段抽出 7 帧。逐帧哈希核对后确认两个视频包含同一组画面，帧顺序相反，均无音轨。用户原句的相似度为正序 0.7117、逆序 0.7159，错误地把逆序排在更前。「男人和女人本来脸贴得很近，然后各自向后退，距离越来越远」的相似度为正序 0.7004、逆序 0.7074。当前全窗余弦排序在这个样本中无法可靠地区分动作先后。

进一步对两部原创分镜分别编码早、晚两个阶段，并对「保持距离」和「脸靠得很近」各三种描述取均值。两部片的后半段中，两组描述的相似度都升高；以“贴近分数减保持距离分数”的变化衡量，《站台微光》为 -0.00049，《雨夜窗边》为 -0.00281。实际画面是逐渐靠近，但此单次实验没有得到正向的状态差。各段时间、全部文本与计算方式保存在脚本中，不能仅凭少量提示词将其作为时序精排上线。

```sh
"$cache_dir/venv/bin/python" -B -m 验证.剧情查询 --model "$model" --temporal
```

Linux x86-64，Intel Xeon E-2286G。在只有 `lo` 的网络命名空间和只读工作区、权重目录下，查询、有声片段和纯画面都输出 768 维单位向量。合成验证的两次独立进程，指纹、七个向量的 SHA-256 和余弦分数完全相同。

| 查询 | 红色片段（440 Hz） | 蓝色片段（880 Hz） |
| --- | ---: | ---: |
| 红色画面 | **0.7581** | 0.7076 |
| 蓝色画面 | 0.6973 | **0.7759** |

同样的红色画面有音轨与去除音轨的余弦为 0.9714。一轮中模型初始化 3.23 秒，短查询 0.19–0.30 秒，2 秒有声片段 3.26–4.89 秒。另以 16 秒有声合成窗口试跑，编码需 43.67 秒，进程峰值 RSS 为 2.02 GiB。共享实例上的查询可能等待正在编码的窗口。以上结果覆盖合成素材上的可执行性、跨模态分数与同机复现。真实影片召回率、其他硬件的耗时及跨平台逐值复现仍需以目标设备和素材验证。
