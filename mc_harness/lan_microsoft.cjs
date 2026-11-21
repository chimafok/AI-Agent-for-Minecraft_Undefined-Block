'use strict'

const path = require('node:path')

exports.create = (options) => {
  const upstream = require(path.join(options.apiDir, 'src', 'auth', 'offline.js'))
  const localLogin = upstream.create(options)

  return {
    name: 'lan-microsoft',
    async authenticate (credentials) {
      const { profile } = await localLogin.authenticate(credentials)
      // 用户名在本地作为缓存键。Minecraft 角色由设备码登录后的账号决定。
      return {
        profile,
        botOptions: {
          username: profile.name,
          auth: 'microsoft',
          profilesFolder: options.profilesFolder
        }
      }
    }
  }
}
