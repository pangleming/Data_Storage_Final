# 字段与使用说明

所有 JSONL 使用 UTF-8，每行一个 JSON 对象；CSV 使用 UTF-8 BOM。ASIN 必须按字符串处理。

| 字段 | 含义及注意事项 |
|---|---|
| asin | Amazon 商品标识；不是统一电影作品 ID，不可把同名商品直接删除 |
| url | 采集时的页面地址；失败记录不代表已经保存网页正文 |
| success | 采集器的成功标记；不代表字段完整或一定属于电影 |
| title / title_clean | 页面提取标题及程序清理标题；保留原值 |
| is_movie / movie_reason | 程序分类结果及依据；尚未审定，不能直接当作最终电影分类 |
| year / release_date | 页面年份及日期；可能指商品发行，需和电影上映时间进一步区分 |
| director / actors | 页面提取导演、演员；未完成人物归一和主演身份确认 |
| category / format | 页面分类及商品格式；不等于已经标准化的电影风格及作品版本 |
| rating / imdb_rating | 页面评分；存在评分来源或量表混用的可能，使用前核查 |
| review_count | 页面显示的评论数；不等于 SNAP 文本中该商品的评论条数 |
| scraped_at | 实际采集时间，原始 ISO 时间保留，通常为 UTC；统计说明使用北京时间 |
| http_status / error | HTTP 状态和采集器错误原因；失败原因须结合状态码查看 |
| 其他字段 | studio、run_time、language、subtitles、color、aspect_ratio、brand、price、currency、availability、image_url、feature_bullets 等为页面提取值，不补造缺失值 |

缺标题记录的网页标题候选留在采集负责人的本地目录，需要时可按 ASIN 提供，未经核实且未写回产品记录。
原始网页、网页索引和详细采集证据保存在采集负责人的本地电脑，需要溯源时提供数据版本与 ASIN。
