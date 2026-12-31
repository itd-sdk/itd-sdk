from datetime import datetime
from uuid import UUID

from pydantist import A, Field

from itd.models.base import BaseAPI, BaseModel, BaseRef
from itd.request import Request, Response
from itd.utils import ID


class User(BaseModel):
    id: UUID
    username: str
    display_name: str
    avatar: str
    verified: bool
    # pin
    banner: str | None
    bio: str | None
    followers_count: int | None = None
    following_count: int | None = None
    posts_count: int
    has_subscription: A[bool, Field('hasNuksta')]
    pinned_post_id: UUID | None = None
    is_following_me: A[bool, Field('isFollowedBy')]
    is_me_following: A[bool, Field('isFollowing')]
    # wall_Access, likes_vis
    created_at: datetime
    can_message: bool
    online: bool
    # last_seen

    def follow(self):
        data = self.client.user.follow(self.id)
        assert data.json
        self.followers_count = data.json.get('followersCount')
        self.is_me_following = data.json.get('following', self.is_me_following)  #  todo: why no type hint


class UserRef(BaseRef):
    def get(self):
        return self.client.user.get(self.id)

    def follow(self):
        self.client.user.follow(self.id)


class UserAPI(BaseAPI[User, UserRef]):
    def ref(self, id: ID):
        return UserRef(self.client, id)

    def get(self, id: ID):
        data = self.fetch(id)
        assert data.json
        return User.from_api(self.client, data.json)

    def fetch(self, id: ID) -> Response:
        return self.client.send_request(Request('get', f'users/{id}'))

    def follow(self, id: ID) -> Response:
        return self.client.send_request(Request('post', f'users/{id}/follow'))
