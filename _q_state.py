import sqlite3
c = sqlite3.connect(r'D:\yd126-social-poster\data\state.db')
print('status:', c.execute('select platform, status, count(*) from publishes group by 1,2').fetchall())
print()
print('FAILED rows:')
for r in c.execute("select id, video_uid, platform, status, post_id, substr(error,1,90), updated_at from publishes where status='failed' order by id").fetchall():
    print(' ', r)
print()
print('recent 10:')
for r in c.execute('select id, video_uid, platform, status, post_id, updated_at from publishes order by id desc limit 10').fetchall():
    print(' ', r)
print()
print('videos (recent 6):')
try:
    for r in c.execute('select uid, title, drama_name, language from videos order by rowid desc limit 6').fetchall():
        print(' ', r)
except Exception as e:
    print(' err', e)
    print([x[1] for x in c.execute('PRAGMA table_info(videos)')])
    for r in c.execute('select * from videos order by rowid desc limit 6').fetchall():
        print(' ', r)
