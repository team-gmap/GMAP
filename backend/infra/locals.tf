# 多个文件共用的 locals；只有一个文件用的写在那个文件顶部。
# Locals shared by several files; one used by a single file sits at the top of that file.

locals {
  # 所有资源名的前缀，如 gmap-dev-start-run、gmap-dev-users。以后加 prod 只要另一套 gmap-prod-…，现在这套不用改名。
  # Prefix for every resource name, e.g. gmap-dev-start-run, gmap-dev-users. Adding prod later only adds a
  # gmap-prod-… set; this one keeps its names.
  name = "gmap-${var.environment}"
}
