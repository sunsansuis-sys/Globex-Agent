"""评测详情只能由当前用户读取。先创建受限空文件，再写入内容。"""
import os


def create_private(path):
    if os.name != "nt":
        path.touch(mode=0o600, exist_ok=False)
        return
    import ntsecuritycon
    import win32api
    import win32con
    import win32file
    import win32security as security

    token = security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    owner = security.GetTokenInformation(token, security.TokenUser)[0]
    acl = security.ACL()
    acl.AddAccessAllowedAce(security.ACL_REVISION, ntsecuritycon.FILE_ALL_ACCESS, owner)
    attributes = security.SECURITY_ATTRIBUTES()
    sd = attributes.SECURITY_DESCRIPTOR
    sd.SetSecurityDescriptorDacl(True, acl, False)
    sd.SetSecurityDescriptorControl(security.SE_DACL_PROTECTED, security.SE_DACL_PROTECTED)
    handle = win32file.CreateFile(str(path), win32con.GENERIC_WRITE, 0, attributes,
                                  win32con.CREATE_NEW, win32con.FILE_ATTRIBUTE_NORMAL, None)
    handle.Close()
